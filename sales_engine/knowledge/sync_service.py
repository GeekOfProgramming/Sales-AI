from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from sales_engine.knowledge.accessors import build_frozen_context_ref
from sales_engine.knowledge.github_connector import (
    GitHubFileArtifact,
    GitHubKnowledgeConnector,
    GitHubSyncResult,
)
from sales_engine.knowledge.models import (
    DEFAULT_KNOWLEDGE_ID,
    FrozenKnowledgeContextRef,
    PybimKnowledgeSnapshot,
)
from sales_engine.knowledge.reconciler import (
    KnowledgeReconciliationReport,
    build_proposed_snapshot_from_reconciliation,
    reconcile_knowledge_sources,
)
from sales_engine.knowledge.store import PybimKnowledgeStore
from sales_engine.knowledge.website_verifier import (
    LiveWebsiteVerificationReport,
    PybimWebsiteVerifier,
    WebsiteVerificationRecord,
)

DEFAULT_CACHE_TTL_SECONDS = 86_400  # 24 hours


class KnowledgeSyncRunSummary(BaseModel):
    sync_run_id: str
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    attempted_at: str
    status: Literal["reused_cache", "synced_unchanged", "staged_for_review", "fallback_last_known_good", "failed_no_baseline"]
    reused_cache: bool = False
    active_snapshot_id: Optional[str] = None
    active_approval_revision: Optional[int] = None
    staged_snapshot_id: Optional[str] = None
    resolved_commit_sha: Optional[str] = None
    github_status: Optional[str] = None
    website_status: Optional[str] = None
    last_successful_verification_at: Optional[str] = None
    last_attempted_verification_at: str
    reconciliation: Optional[KnowledgeReconciliationReport] = None
    errors: List[str] = Field(default_factory=list)


class BatchFreshnessResult(BaseModel):
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    checked_at: str
    freshness_state: Literal["fresh", "stale", "never_synced", "unavailable"]
    last_successful_verification_at: Optional[str] = None
    last_attempted_verification_at: Optional[str] = None
    frozen_ref: FrozenKnowledgeContextRef
    refresh_recommended: bool = False


class PybimKnowledgeSyncService:
    """
    Reusable synchronization, freshness caching, reconciliation, and proposed-version
    staging service backed by the existing PybimKnowledgeStore SQLite database.

    Guarantees:
    - No competing database (uses additive tables in PybimKnowledgeStore DB).
    - Explicit manual refresh & configurable cache TTL (never refreshes per company).
    - Safe last-known-good fallback: failed sync never overwrites active verified snapshot.
    - Never auto-activates materially changed catalogs or promotes commercial approvals.
    - No background workers or scheduled execution.
    """

    def __init__(
        self,
        store: PybimKnowledgeStore,
        *,
        github_connector: Optional[GitHubKnowledgeConnector] = None,
        website_verifier: Optional[PybimWebsiteVerifier] = None,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    ):
        self.store = store
        self.github_connector = github_connector or GitHubKnowledgeConnector()
        self.website_verifier = website_verifier or PybimWebsiteVerifier()
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self._lock = threading.RLock()
        self._ensure_sync_schema()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.store.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _ensure_sync_schema(self) -> None:
        with self._lock, self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_sync_runs (
                    sync_run_id TEXT PRIMARY KEY,
                    knowledge_id TEXT NOT NULL,
                    attempted_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reused_cache INTEGER NOT NULL DEFAULT 0,
                    active_snapshot_id TEXT,
                    staged_snapshot_id TEXT,
                    repo TEXT,
                    requested_ref TEXT,
                    resolved_commit_sha TEXT,
                    github_status TEXT,
                    website_status TEXT,
                    source_fingerprint TEXT,
                    is_successful INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_kb_sync_runs_kid_time
                    ON pybim_knowledge_sync_runs (knowledge_id, attempted_at DESC);
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_source_cache (
                    cache_key TEXT PRIMARY KEY,
                    source_kind TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    blob_sha TEXT,
                    content_sha256 TEXT,
                    resolved_commit_sha TEXT,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )

    def _load_cached_github_artifacts(self) -> Dict[str, GitHubFileArtifact]:
        out: Dict[str, GitHubFileArtifact] = {}
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT cache_key, payload_json FROM pybim_knowledge_source_cache WHERE source_kind = 'github_file';"
            ).fetchall()
            for r in rows:
                try:
                    art = GitHubFileArtifact.model_validate_json(r["payload_json"])
                    out[art.source_path] = art
                except Exception:
                    continue
        return out

    def _load_cached_website_pages(self) -> Dict[str, WebsiteVerificationRecord]:
        out: Dict[str, WebsiteVerificationRecord] = {}
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM pybim_knowledge_source_cache WHERE source_kind = 'website_page';"
            ).fetchall()
            for r in rows:
                try:
                    rec = WebsiteVerificationRecord.model_validate_json(r["payload_json"])
                    out[rec.language] = rec
                except Exception:
                    continue
        return out

    def _save_source_cache(
        self,
        github_result: Optional[GitHubSyncResult],
        website_report: Optional[LiveWebsiteVerificationReport],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self._get_conn() as conn:
            if github_result and github_result.resolved_commit_sha:
                for path, art in github_result.artifacts.items():
                    if art.retrieval_status in ("ok", "not_modified"):
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pybim_knowledge_source_cache (
                                cache_key, source_kind, etag, last_modified, blob_sha,
                                content_sha256, resolved_commit_sha, updated_at, payload_json
                            ) VALUES (?, 'github_file', ?, NULL, ?, ?, ?, ?, ?);
                            """,
                            (
                                f"gh:{art.repo}:{art.requested_ref}:{path}",
                                art.etag,
                                art.blob_sha,
                                art.content_sha256,
                                art.resolved_commit_sha,
                                now_iso,
                                art.model_dump_json(),
                            ),
                        )
            if website_report:
                for lang, rec in website_report.pages.items():
                    if rec.retrieval_status in ("verified", "not_modified"):
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pybim_knowledge_source_cache (
                                cache_key, source_kind, etag, last_modified, blob_sha,
                                content_sha256, resolved_commit_sha, updated_at, payload_json
                            ) VALUES (?, 'website_page', ?, ?, NULL, ?, NULL, ?, ?);
                            """,
                            (
                                f"web:{lang}:{rec.requested_url}",
                                rec.etag,
                                rec.last_modified,
                                rec.content_fingerprint,
                                now_iso,
                                rec.model_dump_json(),
                            ),
                        )

    def _get_last_sync_timestamps(self, knowledge_id: str) -> tuple[Optional[str], Optional[str]]:
        with self._get_conn() as conn:
            last_ok = conn.execute(
                """
                SELECT attempted_at FROM pybim_knowledge_sync_runs
                WHERE knowledge_id = ? AND is_successful = 1
                ORDER BY attempted_at DESC LIMIT 1;
                """,
                (knowledge_id,),
            ).fetchone()
            last_any = conn.execute(
                """
                SELECT attempted_at FROM pybim_knowledge_sync_runs
                WHERE knowledge_id = ?
                ORDER BY attempted_at DESC LIMIT 1;
                """,
                (knowledge_id,),
            ).fetchone()
            return (last_ok["attempted_at"] if last_ok else None, last_any["attempted_at"] if last_any else None)

    def _is_fresh(self, last_successful_at: Optional[str], now_dt: datetime) -> bool:
        if not last_successful_at or self.cache_ttl_seconds <= 0:
            return False
        try:
            ts = datetime.fromisoformat(last_successful_at)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return (now_dt - ts).total_seconds() <= self.cache_ttl_seconds
        except Exception:
            return False

    def _persist_sync_run(
        self,
        summary: KnowledgeSyncRunSummary,
        *,
        source_fingerprint: Optional[str] = None,
        is_successful: bool = False,
    ) -> None:
        with self._lock, self._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO pybim_knowledge_sync_runs (
                    sync_run_id, knowledge_id, attempted_at, status, reused_cache,
                    active_snapshot_id, staged_snapshot_id, repo, requested_ref,
                    resolved_commit_sha, github_status, website_status,
                    source_fingerprint, is_successful, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    summary.sync_run_id,
                    summary.knowledge_id,
                    summary.attempted_at,
                    summary.status,
                    1 if summary.reused_cache else 0,
                    summary.active_snapshot_id,
                    summary.staged_snapshot_id,
                    self.github_connector.config.repo,
                    self.github_connector.config.requested_ref,
                    summary.resolved_commit_sha,
                    summary.github_status,
                    summary.website_status,
                    source_fingerprint,
                    1 if is_successful else 0,
                    summary.model_dump_json(),
                ),
            )

    def check_batch_freshness(
        self,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
    ) -> BatchFreshnessResult:
        """
        Batch-start freshness check contract for future 02K-04 consumers.
        Freezes the active snapshot + approval revision once per execution batch
        so consumers never refresh knowledge sources per company.
        """
        active = self.store.get_active_snapshot(knowledge_id)
        if not active:
            raise ValueError(f"No active knowledge snapshot found for '{knowledge_id}'.")
        now_dt = datetime.now(timezone.utc)
        last_ok, last_any = self._get_last_sync_timestamps(knowledge_id)
        if last_ok is None:
            state: Literal["fresh", "stale", "never_synced", "unavailable"] = (
                "unavailable" if last_any is not None else "never_synced"
            )
            refresh_rec = True
        elif self._is_fresh(last_ok, now_dt):
            state = "fresh"
            refresh_rec = False
        else:
            state = "stale"
            refresh_rec = True

        frozen = build_frozen_context_ref(active)
        return BatchFreshnessResult(
            knowledge_id=knowledge_id,
            checked_at=now_dt.isoformat(),
            freshness_state=state,
            last_successful_verification_at=last_ok,
            last_attempted_verification_at=last_any,
            frozen_ref=frozen,
            refresh_recommended=refresh_rec,
        )

    def synchronize(
        self,
        *,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
        explicit_refresh: bool = False,
        verify_live_website: bool = True,
        actor: str = "operator",
    ) -> KnowledgeSyncRunSummary:
        """
        Execute bounded GitHub + optional live website synchronization against the active
        approved Knowledge Base:
        - Reuses fresh cache unless explicit_refresh=True.
        - Never overwrites active snapshot on failure (safe last-known-good fallback).
        - Stages new/changed complete sources as 'proposed' without auto-activating.
        """
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        sync_run_id = f"kbsync_{uuid.uuid4().hex[:12]}"

        active = self.store.get_active_snapshot(knowledge_id)
        last_ok, _ = self._get_last_sync_timestamps(knowledge_id)
        if not active:
            summary = KnowledgeSyncRunSummary(
                sync_run_id=sync_run_id,
                knowledge_id=knowledge_id,
                attempted_at=now_iso,
                status="failed_no_baseline",
                last_successful_verification_at=last_ok,
                last_attempted_verification_at=now_iso,
                errors=["No active approved baseline snapshot exists; import baseline first."],
            )
            self._persist_sync_run(summary, is_successful=False)
            return summary

        if not explicit_refresh and self._is_fresh(last_ok, now_dt):
            summary = KnowledgeSyncRunSummary(
                sync_run_id=sync_run_id,
                knowledge_id=knowledge_id,
                attempted_at=now_iso,
                status="reused_cache",
                reused_cache=True,
                active_snapshot_id=active.snapshot_id,
                active_approval_revision=active.approval_revision,
                last_successful_verification_at=last_ok,
                last_attempted_verification_at=now_iso,
            )
            self._persist_sync_run(summary, is_successful=True)
            return summary

        cached_gh = self._load_cached_github_artifacts()
        gh_res = self.github_connector.fetch_sources(cached_artifacts=cached_gh)

        web_rep: Optional[LiveWebsiteVerificationReport] = None
        if verify_live_website:
            cached_web = self._load_cached_website_pages()
            web_rep = self.website_verifier.verify_all(cached_pages=cached_web)

        self._save_source_cache(gh_res, web_rep)

        active_app = self.store.get_active_approval_revision(knowledge_id)
        rec = reconcile_knowledge_sources(
            active,
            github_result=gh_res,
            website_report=web_rep,
            active_approval=active_app,
        )

        # Incomplete/unavailable GitHub retrieval -> safe last-known-good fallback (no destructive writes!)
        if gh_res.status != "complete":
            summary = KnowledgeSyncRunSummary(
                sync_run_id=sync_run_id,
                knowledge_id=knowledge_id,
                attempted_at=now_iso,
                status="fallback_last_known_good",
                reused_cache=False,
                active_snapshot_id=active.snapshot_id,
                active_approval_revision=active.approval_revision,
                resolved_commit_sha=gh_res.resolved_commit_sha,
                github_status=gh_res.status,
                website_status=web_rep.overall_status if web_rep else "skipped",
                last_successful_verification_at=last_ok,
                last_attempted_verification_at=now_iso,
                reconciliation=rec,
                errors=list(gh_res.errors) + (list(web_rep.limitations) if web_rep else []),
            )
            self._persist_sync_run(summary, source_fingerprint=gh_res.source_fingerprint, is_successful=False)
            return summary

        staged_id: Optional[str] = None
        if rec.safe_to_stage_snapshot:
            proposed = build_proposed_snapshot_from_reconciliation(
                active,
                gh_res,
                rec,
                actor=actor,
            )
            saved_proposed = self.store.save_snapshot(proposed, activate_if_first=False)
            staged_id = saved_proposed.snapshot_id

        final_status: Literal["synced_unchanged", "staged_for_review"] = (
            "staged_for_review" if staged_id is not None else "synced_unchanged"
        )
        summary = KnowledgeSyncRunSummary(
            sync_run_id=sync_run_id,
            knowledge_id=knowledge_id,
            attempted_at=now_iso,
            status=final_status,
            reused_cache=False,
            active_snapshot_id=active.snapshot_id,
            active_approval_revision=active.approval_revision,
            staged_snapshot_id=staged_id,
            resolved_commit_sha=gh_res.resolved_commit_sha,
            github_status=gh_res.status,
            website_status=web_rep.overall_status if web_rep else "skipped",
            last_successful_verification_at=now_iso,
            last_attempted_verification_at=now_iso,
            reconciliation=rec,
            errors=list(gh_res.errors),
        )
        self._persist_sync_run(summary, source_fingerprint=gh_res.source_fingerprint, is_successful=True)
        return summary

    def list_sync_runs(self, knowledge_id: str = DEFAULT_KNOWLEDGE_ID, limit: int = 20) -> List[KnowledgeSyncRunSummary]:
        with self._get_conn() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM pybim_knowledge_sync_runs
                WHERE knowledge_id = ?
                ORDER BY attempted_at DESC LIMIT ?;
                """,
                (knowledge_id, max(1, int(limit))),
            ).fetchall()
            return [KnowledgeSyncRunSummary.model_validate_json(r["payload_json"]) for r in rows]
