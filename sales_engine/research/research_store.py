"""
sales_engine/research/research_store.py
SQLite-based persistent snapshot storage for company research evidence and normalized datasets.
Strictly decoupled from the operational CRM/LeadRegister database.
"""

from __future__ import annotations

import gzip
import os
import hashlib
import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CURRENT_DATASET_SCHEMA_VERSION = "1.0.0"
CURRENT_CRAWLER_VERSION = "2.0.0"
CURRENT_PARSER_VERSION = "2.0.0"

DEFAULT_SNAPSHOT_DIR = Path("data/research_snapshots")
DEFAULT_RESEARCH_DB_PATH = DEFAULT_SNAPSHOT_DIR / "research_cache.sqlite3"


@dataclass
class PageEvidence:
    """Normalized evidence representation for an individual crawled page."""
    snapshot_id: str
    evidence_id: str
    requested_url: str
    resolved_url: str
    page_type: str
    http_status: int
    retrieval_status: str  # "FETCH_SUCCESS", "FETCH_FAILED", "BLOCKED_UNSAFE"
    retrieved_at: str
    title: Optional[str]
    meta_description: Optional[str]
    content_sha256: str
    cleaned_text: str
    raw_html: Optional[str] = None  # Full uncompressed HTML for in-memory use
    links: List[Dict[str, str]] = field(default_factory=list)
    forms: List[Dict[str, Any]] = field(default_factory=list)
    structured_data: List[Dict[str, Any]] = field(default_factory=list)
    error_message: Optional[str] = None
    extraction_quality_status: Optional[str] = None
    extraction_quality_json: Optional[Dict[str, Any]] = None
    body_content_sha256: Optional[str] = None
    raw_response_sha256: Optional[str] = None


@dataclass
class AnalysisChunkRecord:
    """Durable checkpoint record for a single analysis chunk execution."""
    chunk_record_id: str
    analysis_id: str
    candidate_id: str
    snapshot_id: str
    snapshot_checksum: str
    chunk_index: int
    total_chunks: int
    chunk_hash: str
    provider: str
    model: str
    schema_version: str
    prompt_version: str
    status: str  # "COMPLETED", "FAILED", "UNCERTAIN_TIMEOUT"
    created_at: str
    completed_at: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_estimate: Optional[float] = None
    raw_response: Optional[str] = None
    proposed_fields: Dict[str, Any] = field(default_factory=dict)
    error_message: Optional[str] = None
    cycle_id: Optional[str] = None
    plan_id: Optional[str] = None
    plan_version: Optional[str] = None
    batch_stage: Optional[str] = None
    selection_plan_fingerprint: Optional[str] = None
    evidence_ids_json: Optional[str] = None
    requested_fields_json: Optional[str] = None
    transport: Optional[str] = None
    task_version: Optional[str] = None
    knowledge_provenance: Optional[str] = None
    pricing_version: Optional[str] = None
    request_fingerprint: Optional[str] = None


@dataclass
class AnalysisChunkAttemptRecord:
    """Historical audit record for each attempted chunk invocation."""
    attempt_id: str
    chunk_record_id: str
    analysis_id: str
    candidate_id: str
    snapshot_id: str
    snapshot_checksum: str
    chunk_index: int
    total_chunks: int
    chunk_hash: str
    provider: str
    model: str
    schema_version: str
    prompt_version: str
    status: str
    created_at: str
    completed_at: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_estimate: Optional[float] = None
    raw_response: Optional[str] = None
    proposed_fields: Dict[str, Any] = field(default_factory=dict)
    error_message: Optional[str] = None
    cycle_id: Optional[str] = None
    plan_id: Optional[str] = None
    plan_version: Optional[str] = None
    batch_stage: Optional[str] = None
    selection_plan_fingerprint: Optional[str] = None
    evidence_ids_json: Optional[str] = None
    requested_fields_json: Optional[str] = None
    transport: Optional[str] = None
    task_version: Optional[str] = None
    knowledge_provenance: Optional[str] = None
    pricing_version: Optional[str] = None
    request_fingerprint: Optional[str] = None


@dataclass
class CompanyAnalysisRecord:
    """Durable record of an LLM analysis execution linked to a research snapshot."""
    analysis_id: str
    candidate_id: str
    snapshot_id: str
    provider: str
    model: str
    created_at: str
    status: str  # "SUCCESS", "SCHEMA_INVALID", "FAILED", "NOT_CONFIGURED"
    proposed_fields: Dict[str, Any] = field(default_factory=dict)
    raw_response_text: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_estimate: Optional[float] = None
    diagnostic_info: Optional[str] = None
    analyzed_pages_count: int = 0
    chunks_count: int = 0
    omitted_pages_count: int = 0
    provider_calls_count: int = 0
    omitted_pages_reasons: Dict[str, str] = field(default_factory=dict)
    cycle_id: Optional[str] = None
    budget_level: Optional[str] = None
    authorized_cap_micro_usd: Optional[int] = None
    budget_status: Optional[Dict[str, Any]] = None
    # PHASE-02E: Additive Research Commit & Traceability metadata (NULL on legacy rows)
    research_commit_id: Optional[str] = None
    plan_id: Optional[str] = None
    batch_stage: Optional[str] = None
    research_mode: Optional[str] = None
    transport: Optional[str] = None
    operator_id: Optional[str] = None
    selection_plan_fingerprint: Optional[str] = None
    request_fingerprint: Optional[str] = None
    knowledge_version: Optional[str] = None
    vocabulary_version: Optional[str] = None
    pricing_version: Optional[str] = None
    snapshot_checksum: Optional[str] = None
    requested_fields: List[str] = field(default_factory=list)
    planned_evidence_ids: List[str] = field(default_factory=list)
    dispatched_evidence_ids: List[str] = field(default_factory=list)
    dispatched_urls: List[str] = field(default_factory=list)
    selected_not_dispatched_ids: List[str] = field(default_factory=list)


@dataclass
class ResearchSnapshot:
    """Metadata and status record for an immutable research crawl snapshot."""
    snapshot_id: str
    candidate_id: str
    canonical_domain: str
    company_name: str
    created_at: str
    completed_at: Optional[str]
    crawler_version: str
    parser_version: str
    dataset_schema_version: str
    research_status: str  # "complete", "partial", "failed"
    pages_attempted: int
    pages_succeeded: int
    content_checksum: str  # Combined SHA-256 of all page contents
    diagnostic_info: Optional[str] = None
    pages: List[PageEvidence] = field(default_factory=list)
    parent_snapshot_id: Optional[str] = None


class ResearchSnapshotStore:
    """
    Authoritative SQLite store for research snapshots and page evidence.
    Supports atomic transactions, zlib/gzip HTML compression, and immutable versioning.
    """

    def __init__(self, db_path: Optional[Path | str] = None, *, init_db: bool = True):
        if db_path is not None:
            self.db_path = Path(db_path)
        else:
            env_db = os.getenv("SALESAI_RESEARCH_CACHE_DB")
            if env_db:
                self.db_path = Path(env_db)
            else:
                self.db_path = DEFAULT_RESEARCH_DB_PATH

        if init_db:
            self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._get_connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS research_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    canonical_domain TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    crawler_version TEXT NOT NULL,
                    parser_version TEXT NOT NULL,
                    dataset_schema_version TEXT NOT NULL,
                    research_status TEXT NOT NULL,
                    pages_attempted INTEGER NOT NULL DEFAULT 0,
                    pages_succeeded INTEGER NOT NULL DEFAULT 0,
                    content_checksum TEXT NOT NULL,
                    diagnostic_info TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_candidate_id
                    ON research_snapshots (candidate_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_snapshots_canonical_domain
                    ON research_snapshots (canonical_domain);

                CREATE TABLE IF NOT EXISTS page_evidences (
                    page_id TEXT PRIMARY KEY,
                    snapshot_id TEXT NOT NULL,
                    evidence_id TEXT NOT NULL,
                    page_order INTEGER NOT NULL,
                    requested_url TEXT NOT NULL,
                    resolved_url TEXT NOT NULL,
                    page_type TEXT NOT NULL,
                    http_status INTEGER NOT NULL,
                    retrieval_status TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    title TEXT,
                    meta_description TEXT,
                    content_sha256 TEXT NOT NULL,
                    cleaned_text TEXT NOT NULL,
                    compressed_raw_html BLOB,
                    links_json TEXT,
                    forms_json TEXT,
                    structured_data_json TEXT,
                    error_message TEXT,
                    extraction_quality_status TEXT,
                    extraction_quality_json TEXT,
                    body_content_sha256 TEXT,
                    raw_response_sha256 TEXT,
                    FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE,
                    UNIQUE(snapshot_id, evidence_id)
                );

                CREATE INDEX IF NOT EXISTS idx_page_evidences_snapshot
                    ON page_evidences (snapshot_id, page_order ASC);

                CREATE TABLE IF NOT EXISTS analysis_chunk_checkpoints (
                    chunk_record_id TEXT PRIMARY KEY,
                    analysis_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    snapshot_checksum TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    total_chunks INTEGER NOT NULL,
                    chunk_hash TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cost_estimate REAL,
                    raw_response TEXT,
                    proposed_fields_json TEXT NOT NULL,
                    error_message TEXT,
                    FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE,
                    UNIQUE(candidate_id, snapshot_id, snapshot_checksum, chunk_index, chunk_hash, provider, model, schema_version, prompt_version)
                );

                CREATE INDEX IF NOT EXISTS idx_chunk_analysis
                    ON analysis_chunk_checkpoints (analysis_id, chunk_index ASC);

                CREATE INDEX IF NOT EXISTS idx_chunk_candidate_snapshot
                    ON analysis_chunk_checkpoints (candidate_id, snapshot_id);

                CREATE TABLE IF NOT EXISTS analysis_chunk_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    chunk_record_id TEXT NOT NULL,
                    analysis_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    snapshot_checksum TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    total_chunks INTEGER NOT NULL,
                    chunk_hash TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cost_estimate REAL,
                    raw_response TEXT,
                    proposed_fields_json TEXT NOT NULL,
                    error_message TEXT,
                    FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_attempts_candidate_snapshot
                    ON analysis_chunk_attempts (candidate_id, snapshot_id, chunk_index ASC);

                CREATE INDEX IF NOT EXISTS idx_attempts_chunk_hash
                    ON analysis_chunk_attempts (candidate_id, chunk_hash, created_at DESC);

                CREATE TABLE IF NOT EXISTS company_analysis_records (
                    analysis_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    proposed_fields_json TEXT NOT NULL,
                    raw_response_text TEXT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cost_estimate REAL,
                    diagnostic_info TEXT,
                    analyzed_pages_count INTEGER DEFAULT 0,
                    chunks_count INTEGER DEFAULT 0,
                    omitted_pages_count INTEGER DEFAULT 0,
                    provider_calls_count INTEGER DEFAULT 0,
                    omitted_pages_reasons_json TEXT,
                    FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_analysis_candidate
                    ON company_analysis_records (candidate_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_analysis_snapshot
                    ON company_analysis_records (snapshot_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS research_plans (
                    plan_id TEXT PRIMARY KEY,
                    plan_version TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    cycle_id TEXT,
                    snapshot_id TEXT NOT NULL,
                    snapshot_checksum TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    research_mode TEXT NOT NULL,
                    target_fields_json TEXT NOT NULL,
                    initial_evidence_ids_json TEXT NOT NULL,
                    supplementary_evidence_ids_json TEXT NOT NULL,
                    analyzed_evidence_ids_json TEXT NOT NULL,
                    selection_plan_fingerprint TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    transport TEXT,
                    pricing_version TEXT,
                    knowledge_provenance TEXT,
                    vocabulary_version TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_research_plans_cand_snap
                    ON research_plans (candidate_id, snapshot_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS provider_field_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    analysis_id TEXT NOT NULL,
                    chunk_record_id TEXT,
                    field_name TEXT NOT NULL,
                    proposed_value TEXT,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    transport TEXT,
                    source_url TEXT,
                    evidence_excerpt TEXT,
                    source_content_sha256 TEXT,
                    evidence_strength TEXT NOT NULL DEFAULT 'MODERATE',
                    task_mode TEXT NOT NULL DEFAULT 'FULL_RESEARCH',
                    validation_status TEXT NOT NULL DEFAULT 'VALID',
                    verification_outcome TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_pfp_cand_snap
                    ON provider_field_proposals (candidate_id, snapshot_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS company_qualification_assessments (
                    assessment_id TEXT PRIMARY KEY,
                    assessment_version INTEGER NOT NULL DEFAULT 1,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT,
                    snapshot_checksum TEXT,
                    canonical_domain TEXT NOT NULL,
                    evidence_fingerprint TEXT NOT NULL,
                    knowledge_version TEXT,
                    strategy_version TEXT,
                    vocabulary_version TEXT,
                    assessment_status TEXT NOT NULL,
                    company_type TEXT NOT NULL,
                    company_tier TEXT NOT NULL,
                    strategic_relevance_score REAL NOT NULL,
                    strategic_fit_band TEXT NOT NULL,
                    priority_recommendation TEXT NOT NULL,
                    evidence_confidence REAL NOT NULL,
                    evidence_coverage REAL NOT NULL,
                    assessment_json TEXT NOT NULL,
                    operator_review_status TEXT NOT NULL DEFAULT 'UNREVIEWED',
                    evaluated_by TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_qual_assess_cand
                    ON company_qualification_assessments (candidate_id, assessment_version DESC, created_at DESC);
            """)
            self._ensure_incremental_columns(conn)
            self._ensure_commit_columns(conn)
            # Migrate company_analysis_records for new columns if they do not exist
            cols_analysis = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
            if "analyzed_pages_count" not in cols_analysis:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN analyzed_pages_count INTEGER DEFAULT 0;")
            if "chunks_count" not in cols_analysis:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN chunks_count INTEGER DEFAULT 0;")
            if "omitted_pages_count" not in cols_analysis:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN omitted_pages_count INTEGER DEFAULT 0;")
            if "provider_calls_count" not in cols_analysis:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN provider_calls_count INTEGER DEFAULT 0;")
            if "omitted_pages_reasons_json" not in cols_analysis:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN omitted_pages_reasons_json TEXT;")

            # Additive idempotent migration for page_evidences extraction quality metadata (PHASE-02B-01)
            cols_pages = {r[1] for r in conn.execute("PRAGMA table_info(page_evidences);").fetchall()}
            if "extraction_quality_status" not in cols_pages:
                conn.execute("ALTER TABLE page_evidences ADD COLUMN extraction_quality_status TEXT;")
            if "extraction_quality_json" not in cols_pages:
                conn.execute("ALTER TABLE page_evidences ADD COLUMN extraction_quality_json TEXT;")
            if "body_content_sha256" not in cols_pages:
                conn.execute("ALTER TABLE page_evidences ADD COLUMN body_content_sha256 TEXT;")
            if "raw_response_sha256" not in cols_pages:
                conn.execute("ALTER TABLE page_evidences ADD COLUMN raw_response_sha256 TEXT;")

            # Additive idempotent durable crawl frontier & continuation run tables (PHASE-02B-02)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS crawl_frontier_entries (
                    frontier_entry_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    authorized_domain TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,
                    original_url TEXT NOT NULL,
                    discovery_source TEXT NOT NULL,
                    parent_url TEXT,
                    depth INTEGER NOT NULL DEFAULT 0,
                    page_type TEXT NOT NULL DEFAULT 'OTHER',
                    priority_score INTEGER NOT NULL DEFAULT 40,
                    frontier_state TEXT NOT NULL,
                    retrieval_status TEXT,
                    extraction_quality_status TEXT,
                    http_status INTEGER,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_attempt_at TEXT,
                    last_error_class TEXT,
                    last_error_message TEXT,
                    retry_eligible INTEGER NOT NULL DEFAULT 0,
                    next_eligible_retry_at TEXT,
                    source_snapshot_id TEXT,
                    last_snapshot_id TEXT,
                    frozen_context_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(candidate_id, authorized_domain, normalized_url)
                );

                CREATE INDEX IF NOT EXISTS idx_frontier_candidate_state
                    ON crawl_frontier_entries (candidate_id, authorized_domain, frontier_state, priority_score DESC);

                CREATE TABLE IF NOT EXISTS crawl_continuation_runs (
                    run_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    authorized_domain TEXT NOT NULL,
                    parent_snapshot_id TEXT,
                    result_snapshot_id TEXT,
                    status TEXT NOT NULL,
                    requested_max_pages INTEGER NOT NULL DEFAULT 20,
                    previous_pages_count INTEGER NOT NULL DEFAULT 0,
                    newly_retrieved_count INTEGER NOT NULL DEFAULT 0,
                    usable_content_count INTEGER NOT NULL DEFAULT 0,
                    remaining_frontier_count INTEGER NOT NULL DEFAULT 0,
                    retry_eligible_failures_count INTEGER NOT NULL DEFAULT 0,
                    terminal_failures_count INTEGER NOT NULL DEFAULT 0,
                    incomplete_extraction_count INTEGER NOT NULL DEFAULT 0,
                    diagnostic_summary TEXT,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_crawl_runs_candidate
                    ON crawl_continuation_runs (candidate_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS research_page_selections (
                    selection_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    snapshot_checksum TEXT NOT NULL,
                    selection_mode TEXT NOT NULL,
                    selected_evidence_ids_json TEXT NOT NULL,
                    excluded_evidence_ids_json TEXT NOT NULL,
                    content_fingerprints_json TEXT NOT NULL,
                    selection_policy_version TEXT NOT NULL,
                    selection_plan_fingerprint TEXT NOT NULL,
                    knowledge_provenance_json TEXT,
                    operator_id TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_page_selections_cand_snap
                    ON research_page_selections (candidate_id, snapshot_id, is_active, created_at DESC);
            """)
            # PRE-04: Eagerly apply idempotent additive page-selection columns during startup init
            self._ensure_page_selection_columns(conn)
            conn.commit()

            # Execute transactional migration for analysis_chunk_checkpoints schema & constraints
            self._migrate_chunk_checkpoints_table(conn)

            # Execute transactional, versioned additive migration for durable research budget
            from sales_engine.research.research_budget import apply_research_budget_migrations
            apply_research_budget_migrations(conn)

    def get_budget_store(self, *, apply_migrations: bool = True):
        """Return a ResearchBudgetStore bound to this snapshot store's SQLite database."""
        from sales_engine.research.research_budget import ResearchBudgetStore
        return ResearchBudgetStore(str(self.db_path), apply_migrations=apply_migrations)

    def _migrate_chunk_checkpoints_table(self, conn: sqlite3.Connection) -> None:
        """
        Transactional, versioned SQLite migration for analysis_chunk_checkpoints.
        Ensures the table has the complete contract identity unique constraint:
        UNIQUE(candidate_id, snapshot_id, snapshot_checksum, chunk_index, chunk_hash, provider, model, schema_version, prompt_version)
        Preserves all historical rows, backs them up prior to table rebuild, and safely rolls back on any error.
        """
        tbl_info = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='analysis_chunk_checkpoints';").fetchone()
        if not tbl_info:
            return

        expected_cols = {
            "chunk_record_id", "analysis_id", "candidate_id", "snapshot_id", "snapshot_checksum",
            "chunk_index", "total_chunks", "chunk_hash", "provider", "model", "schema_version",
            "prompt_version", "status", "created_at", "completed_at", "input_tokens",
            "output_tokens", "cost_estimate", "raw_response", "proposed_fields_json", "error_message"
        }
        current_cols = {r[1] for r in conn.execute("PRAGMA table_info(analysis_chunk_checkpoints);").fetchall()}

        expected_unique = [
            "candidate_id", "snapshot_id", "snapshot_checksum", "chunk_index",
            "chunk_hash", "provider", "model", "schema_version", "prompt_version"
        ]
        has_correct_unique = False
        idx_list = conn.execute("PRAGMA index_list(analysis_chunk_checkpoints);").fetchall()
        for idx in idx_list:
            if idx[2]:  # unique == 1
                cols = [c[2] for c in conn.execute(f"PRAGMA index_info('{idx[1]}');").fetchall()]
                if cols == expected_unique:
                    has_correct_unique = True
                    break

        # If columns and uniqueness match, no migration needed
        if expected_cols.issubset(current_cols) and has_correct_unique:
            return

        logger.info("Migrating analysis_chunk_checkpoints to V2.2.2 full contract identity schema...")

        # 1. Back up existing table outside main DDL transaction so backup is retained
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _backup_analysis_chunk_checkpoints AS SELECT * FROM analysis_chunk_checkpoints;")

        # 2. Transactional rebuild with foreign_keys = OFF during swap
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE analysis_chunk_checkpoints_v222 (
                        chunk_record_id TEXT PRIMARY KEY,
                        analysis_id TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        snapshot_id TEXT NOT NULL,
                        snapshot_checksum TEXT NOT NULL,
                        chunk_index INTEGER NOT NULL,
                        total_chunks INTEGER NOT NULL,
                        chunk_hash TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        schema_version TEXT NOT NULL,
                        prompt_version TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        completed_at TEXT,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        cost_estimate REAL,
                        raw_response TEXT,
                        proposed_fields_json TEXT NOT NULL,
                        error_message TEXT,
                        FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE,
                        UNIQUE(candidate_id, snapshot_id, snapshot_checksum, chunk_index, chunk_hash, provider, model, schema_version, prompt_version)
                    );
                """)

                # Copy existing data safely, supplying defaults for any newly introduced columns
                common_cols = [c for c in [
                    "chunk_record_id", "analysis_id", "candidate_id", "snapshot_id", "snapshot_checksum",
                    "chunk_index", "total_chunks", "chunk_hash", "provider", "model", "schema_version",
                    "prompt_version", "status", "created_at", "completed_at", "input_tokens",
                    "output_tokens", "cost_estimate", "raw_response", "proposed_fields_json", "error_message"
                ] if c in current_cols]

                cols_clause = ", ".join(common_cols)
                conn.execute(f"""
                    INSERT INTO analysis_chunk_checkpoints_v222 ({cols_clause})
                    SELECT {cols_clause} FROM analysis_chunk_checkpoints;
                """)

                conn.execute("DROP TABLE analysis_chunk_checkpoints;")
                conn.execute("ALTER TABLE analysis_chunk_checkpoints_v222 RENAME TO analysis_chunk_checkpoints;")

                # Recreate auxiliary indexes
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_chunk_analysis
                        ON analysis_chunk_checkpoints (analysis_id, chunk_index ASC);
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_chunk_candidate_snapshot
                        ON analysis_chunk_checkpoints (candidate_id, snapshot_id);
                """)
            logger.info("Successfully migrated analysis_chunk_checkpoints table to V2.2.2.")
        except Exception as e:
            logger.error(f"Migration of analysis_chunk_checkpoints failed, rolled back: {e}", exc_info=True)
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")

    def create_snapshot(
        self,
        candidate_id: str,
        canonical_domain: str,
        company_name: str,
        pages: List[PageEvidence],
        research_status: str = "complete",
        diagnostic_info: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        created_at: Optional[str] = None,
        parent_snapshot_id: Optional[str] = None,
    ) -> ResearchSnapshot:
        """
        Atomically persist a completed or partial research crawl snapshot.
        Compresses raw HTML payloads with gzip to preserve disk budget.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        sid = snapshot_id or f"snap_{uuid.uuid4().hex[:16]}"
        c_at = created_at or now_iso

        pages_attempted = len(pages)
        pages_succeeded = sum(1 for p in pages if p.retrieval_status == "FETCH_SUCCESS")

        # Determine overall status if not explicitly set
        if pages_succeeded == 0 and pages_attempted > 0:
            actual_status = "failed"
        elif pages_succeeded < pages_attempted:
            actual_status = "partial" if research_status == "complete" else research_status
        else:
            actual_status = research_status

        # Deterministic content checksum across all successful page contents
        # Also guard against duplicate evidence_id values (PHASE-02B-02 defense-in-depth)
        used_ev_ids = set()
        next_ev_seq = 1
        hasher = hashlib.sha256()
        for p in pages:
            p.snapshot_id = sid
            if not p.evidence_id or p.evidence_id in used_ev_ids:
                while f"EV_{next_ev_seq:02d}" in used_ev_ids:
                    next_ev_seq += 1
                p.evidence_id = f"EV_{next_ev_seq:02d}"
                next_ev_seq += 1
            used_ev_ids.add(p.evidence_id)
            hasher.update(p.evidence_id.encode("utf-8"))
            hasher.update(p.content_sha256.encode("utf-8"))
        combined_checksum = hasher.hexdigest()

        snapshot = ResearchSnapshot(
            snapshot_id=sid,
            candidate_id=candidate_id,
            canonical_domain=canonical_domain,
            company_name=company_name,
            created_at=c_at,
            completed_at=now_iso,
            crawler_version=CURRENT_CRAWLER_VERSION,
            parser_version=CURRENT_PARSER_VERSION,
            dataset_schema_version=CURRENT_DATASET_SCHEMA_VERSION,
            research_status=actual_status,
            pages_attempted=pages_attempted,
            pages_succeeded=pages_succeeded,
            content_checksum=combined_checksum,
            diagnostic_info=diagnostic_info,
            pages=pages,
            parent_snapshot_id=parent_snapshot_id,
        )

        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO research_snapshots (
                    snapshot_id, candidate_id, canonical_domain, company_name,
                    created_at, completed_at, crawler_version, parser_version,
                    dataset_schema_version, research_status, pages_attempted,
                    pages_succeeded, content_checksum, diagnostic_info
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    snapshot.snapshot_id,
                    snapshot.candidate_id,
                    snapshot.canonical_domain,
                    snapshot.company_name,
                    snapshot.created_at,
                    snapshot.completed_at,
                    snapshot.crawler_version,
                    snapshot.parser_version,
                    snapshot.dataset_schema_version,
                    snapshot.research_status,
                    snapshot.pages_attempted,
                    snapshot.pages_succeeded,
                    snapshot.content_checksum,
                    snapshot.diagnostic_info,
                ),
            )

            for order_idx, p in enumerate(pages, 1):
                page_id = f"{sid}_{p.evidence_id}"
                comp_html = None
                if p.raw_html:
                    comp_html = gzip.compress(p.raw_html.encode("utf-8"))

                conn.execute(
                    """
                    INSERT INTO page_evidences (
                        page_id, snapshot_id, evidence_id, page_order,
                        requested_url, resolved_url, page_type, http_status,
                        retrieval_status, retrieved_at, title, meta_description,
                        content_sha256, cleaned_text, compressed_raw_html,
                        links_json, forms_json, structured_data_json, error_message,
                        extraction_quality_status, extraction_quality_json,
                        body_content_sha256, raw_response_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        page_id,
                        p.snapshot_id,
                        p.evidence_id,
                        order_idx,
                        p.requested_url,
                        p.resolved_url,
                        p.page_type,
                        p.http_status,
                        p.retrieval_status,
                        p.retrieved_at,
                        p.title,
                        p.meta_description,
                        p.content_sha256,
                        p.cleaned_text,
                        comp_html,
                        json.dumps(p.links, ensure_ascii=False),
                        json.dumps(p.forms, ensure_ascii=False),
                        json.dumps(p.structured_data, ensure_ascii=False),
                        p.error_message,
                        p.extraction_quality_status,
                        json.dumps(p.extraction_quality_json, ensure_ascii=False) if p.extraction_quality_json is not None else None,
                        p.body_content_sha256,
                        p.raw_response_sha256,
                    ),
                )
            conn.commit()

        logger.info(f"Persisted research snapshot {sid} for candidate {candidate_id} ({pages_succeeded}/{pages_attempted} pages)")
        return snapshot

    def get_authoritative_active_snapshot(
        self,
        candidate_id: str,
        *,
        authorized_domain: Optional[str] = None,
        domain_migration_store: Optional[Any] = None,
        registered_domain: Optional[str] = None,
        load_raw_html: bool = False,
    ) -> Optional[ResearchSnapshot]:
        """
        Resolve the single authoritative active ResearchSnapshot for `candidate_id`.

        Contract (STAB-05B-R):
        - Never blindly activates a snapshot solely by newest timestamp.
        - Validates candidate identity, domain compatibility, non-empty usable evidence
          (pages_succeeded > 0), and checksum integrity.
        - Prefers the valid cumulative snapshot recorded by the latest completed/partial
          continuation run over stale parent snapshots, and refuses to replace a valid
          snapshot with a failed/0-page snapshot.
        - Strictly read-only (zero mutations).
        """
        from sales_engine.research.domain_migration import is_same_registrable_domain, strip_www_prefix

        if not self.db_path.exists():
            return None

        target_norm = strip_www_prefix(authorized_domain) if authorized_domain else None

        def _is_domain_ok(row_dom_raw: Optional[str]) -> bool:
            if domain_migration_store is not None:
                try:
                    return bool(
                        domain_migration_store.is_snapshot_domain_compatible(
                            candidate_id, row_dom_raw, registered_domain
                        )
                    )
                except Exception:
                    pass
            if not target_norm:
                return True
            row_dom = strip_www_prefix(row_dom_raw or "")
            return bool(row_dom and (row_dom == target_norm or is_same_registrable_domain(row_dom, target_norm)))

        def _is_snapshot_row_valid(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
            if row["candidate_id"] != candidate_id:
                return False
            if not _is_domain_ok(row["canonical_domain"]):
                return False
            if int(row["pages_succeeded"] or 0) <= 0:
                return False
            if not (row["content_checksum"] or "").strip():
                return False
            actual_cnt = conn.execute(
                "SELECT COUNT(*) FROM page_evidences WHERE snapshot_id = ?;",
                (row["snapshot_id"],),
            ).fetchone()[0]
            if actual_cnt <= 0:
                return False
            return True

        with self._get_connection() as conn:
            # 1. Check cumulative continuation lineage if table exists
            has_runs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='crawl_continuation_runs';"
            ).fetchone()
            lineage_children: Dict[str, str] = {}
            preferred_ids: List[str] = []
            if has_runs:
                run_rows = conn.execute(
                    """
                    SELECT parent_snapshot_id, result_snapshot_id, status, usable_content_count, completed_at
                    FROM crawl_continuation_runs
                    WHERE candidate_id = ? AND result_snapshot_id IS NOT NULL AND result_snapshot_id != ''
                    ORDER BY COALESCE(completed_at, updated_at, started_at) DESC, rowid DESC;
                    """,
                    (candidate_id,),
                ).fetchall()
                for rr in run_rows:
                    rsid = rr["result_snapshot_id"]
                    psid = rr["parent_snapshot_id"]
                    if psid and rsid and psid != rsid and psid not in lineage_children:
                        lineage_children[psid] = rsid
                    if rsid and rsid not in preferred_ids and (rr["status"] or "").upper() in (
                        "COMPLETED",
                        "PARTIAL",
                        "FRONTIER_EXHAUSTED",
                        "NO_ELIGIBLE_PENDING",
                    ):
                        preferred_ids.append(rsid)

            all_rows = conn.execute(
                """
                SELECT * FROM research_snapshots
                WHERE candidate_id = ?
                ORDER BY created_at DESC, rowid DESC;
                """,
                (candidate_id,),
            ).fetchall()
            if not all_rows:
                return None

            row_by_id = {r["snapshot_id"]: r for r in all_rows}

            # Prefer the latest valid continuation result snapshot (following cumulative lineage)
            for pid in preferred_ids:
                cand_row = row_by_id.get(pid)
                if cand_row is not None and _is_snapshot_row_valid(conn, cand_row):
                    return self._build_snapshot_from_row(conn, cand_row, load_raw_html=load_raw_html)

            # Next, prefer the most recent valid snapshot that is not superseded by a valid child in lineage
            valid_rows = [r for r in all_rows if _is_snapshot_row_valid(conn, r)]
            if valid_rows:
                valid_ids = {r["snapshot_id"] for r in valid_rows}
                for vr in valid_rows:
                    child_id = lineage_children.get(vr["snapshot_id"])
                    if child_id and child_id in valid_ids:
                        continue
                    return self._build_snapshot_from_row(conn, vr, load_raw_html=load_raw_html)
                return self._build_snapshot_from_row(conn, valid_rows[0], load_raw_html=load_raw_html)

            # Fallback: return most recent domain-compatible snapshot (e.g. 0-page crawl failure for diagnostics)
            for r in all_rows:
                if _is_domain_ok(r["canonical_domain"]):
                    return self._build_snapshot_from_row(conn, r, load_raw_html=load_raw_html)
            return None

    def get_latest_snapshot(self, candidate_id: str, load_raw_html: bool = False) -> Optional[ResearchSnapshot]:
        """Retrieve the most recent snapshot for a candidate."""
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM research_snapshots
                WHERE candidate_id = ?
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (candidate_id,),
            ).fetchone()

            if not row:
                return None

            return self._build_snapshot_from_row(conn, row, load_raw_html=load_raw_html)

    def get_latest_snapshot_for_domain(
        self,
        candidate_id: str,
        canonical_domain: str,
        load_raw_html: bool = False,
    ) -> Optional[ResearchSnapshot]:
        """Retrieve the most recent snapshot for a candidate matching the given canonical/registrable domain."""
        from sales_engine.research.domain_migration import is_same_registrable_domain, strip_www_prefix

        target_norm = strip_www_prefix(canonical_domain)
        if not target_norm:
            return None
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM research_snapshots
                WHERE candidate_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id,),
            ).fetchall()
            for row in rows:
                row_dom = strip_www_prefix(row["canonical_domain"])
                if row_dom and (row_dom == target_norm or is_same_registrable_domain(row_dom, target_norm)):
                    return self._build_snapshot_from_row(conn, row, load_raw_html=load_raw_html)
        return None

    def get_snapshot_by_id(self, snapshot_id: str, load_raw_html: bool = False) -> Optional[ResearchSnapshot]:
        """Retrieve a specific snapshot by its unique ID."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM research_snapshots WHERE snapshot_id = ?;",
                (snapshot_id,),
            ).fetchone()

            if not row:
                return None

            return self._build_snapshot_from_row(conn, row, load_raw_html=load_raw_html)

    def list_snapshots_for_candidate(self, candidate_id: str) -> List[Dict[str, Any]]:
        """List summary metadata of all historical snapshots for a candidate."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_id, candidate_id, canonical_domain, company_name,
                       created_at, completed_at, research_status, pages_attempted,
                       pages_succeeded, content_checksum
                FROM research_snapshots
                WHERE candidate_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id,),
            ).fetchall()

            return [dict(r) for r in rows]

    def get_raw_html(self, snapshot_id: str, target_identifier: str) -> Optional[str]:
        """
        Decompress and retrieve raw HTML for a single stored evidence item.
        target_identifier can be an evidence_id (e.g. 'EV_01') or a URL.
        Fails safely and returns None if corrupt or missing.
        """
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT compressed_raw_html FROM page_evidences
                WHERE snapshot_id = ? AND (evidence_id = ? OR requested_url = ? OR resolved_url = ?);
                """,
                (snapshot_id, target_identifier, target_identifier, target_identifier),
            ).fetchone()

            if not row or not row["compressed_raw_html"]:
                return None

            try:
                return gzip.decompress(row["compressed_raw_html"]).decode("utf-8", errors="replace")
            except Exception as e:
                logger.warning(f"Failed to decompress raw HTML for snapshot {snapshot_id}, target {target_identifier}: {e}")
                return None

    def export_normalized_dataset(self, snapshot_id: str) -> Dict[str, Any]:
        """
        Export a provider-independent, deterministic, frozen JSON dataset
        suitable for reproducible multi-model LLM benchmarking.
        """
        snapshot = self.get_snapshot_by_id(snapshot_id, load_raw_html=False)
        if not snapshot:
            raise KeyError(f"Snapshot ID not found: {snapshot_id}")

        evidence_docs = []
        combined_text_parts = []

        for p in snapshot.pages:
            doc = {
                "snapshot_id": snapshot.snapshot_id,
                "evidence_id": p.evidence_id,
                "source_url": p.resolved_url,
                "page_type": p.page_type,
                "title": p.title or "",
                "retrieved_at": p.retrieved_at,
                "content_sha256": p.content_sha256,
                "cleaned_text": p.cleaned_text,
                "links": p.links,
                "forms": p.forms,
                "structured_data": p.structured_data,
            }
            evidence_docs.append(doc)

            if p.retrieval_status == "FETCH_SUCCESS" and p.cleaned_text.strip():
                combined_text_parts.append(
                    f"--- DOCUMENT {p.evidence_id} ---\n"
                    f"URL: {p.resolved_url}\n"
                    f"Type: {p.page_type}\n"
                    f"Title: {p.title or ''}\n"
                    f"Content:\n{p.cleaned_text.strip()}\n"
                )

        combined_research_text = "\n".join(combined_text_parts)

        # Compute stable dataset SHA-256 over normalized canonical JSON representation
        raw_dataset_bytes = json.dumps(
            {
                "snapshot_id": snapshot.snapshot_id,
                "candidate_id": snapshot.candidate_id,
                "canonical_domain": snapshot.canonical_domain,
                "dataset_schema_version": snapshot.dataset_schema_version,
                "evidence_documents": evidence_docs,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        dataset_sha256 = hashlib.sha256(raw_dataset_bytes).hexdigest()

        return {
            "dataset_version": snapshot.dataset_schema_version,
            "dataset_sha256": dataset_sha256,
            "dataset_checksum_sha256": snapshot.content_checksum,
            "snapshot_id": snapshot.snapshot_id,
            "candidate_id": snapshot.candidate_id,
            "canonical_domain": snapshot.canonical_domain,
            "company_name": snapshot.company_name,
            "created_at": snapshot.created_at,
            "research_status": snapshot.research_status,
            "pages_count": len(evidence_docs),
            "total_evidence_documents": len(evidence_docs),
            "evidence_documents": evidence_docs,
            "combined_research_text": combined_research_text,
        }

    def save_chunk_checkpoint(self, record: AnalysisChunkRecord) -> None:
        """
        Persist or update an analysis chunk execution checkpoint,
        and append an immutable audit record to analysis_chunk_attempts.
        """
        with self._get_connection() as conn:
            self._ensure_incremental_columns(conn)
            self._ensure_commit_columns(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO analysis_chunk_checkpoints (
                    chunk_record_id, analysis_id, candidate_id, snapshot_id,
                    snapshot_checksum, chunk_index, total_chunks, chunk_hash,
                    provider, model, schema_version, prompt_version, status,
                    created_at, completed_at, input_tokens, output_tokens,
                    cost_estimate, raw_response, proposed_fields_json, error_message,
                    cycle_id, plan_id, plan_version, batch_stage,
                    selection_plan_fingerprint, evidence_ids_json, requested_fields_json,
                    transport, task_version, knowledge_provenance, pricing_version, request_fingerprint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.chunk_record_id,
                    record.analysis_id,
                    record.candidate_id,
                    record.snapshot_id,
                    record.snapshot_checksum,
                    record.chunk_index,
                    record.total_chunks,
                    record.chunk_hash,
                    record.provider,
                    record.model,
                    record.schema_version,
                    record.prompt_version,
                    record.status,
                    record.created_at,
                    record.completed_at,
                    record.input_tokens,
                    record.output_tokens,
                    record.cost_estimate,
                    record.raw_response,
                    json.dumps(record.proposed_fields, ensure_ascii=False),
                    record.error_message,
                    record.cycle_id,
                    record.plan_id,
                    record.plan_version,
                    record.batch_stage,
                    record.selection_plan_fingerprint,
                    record.evidence_ids_json,
                    record.requested_fields_json,
                    record.transport,
                    record.task_version,
                    record.knowledge_provenance,
                    record.pricing_version,
                    record.request_fingerprint,
                ),
            )

            # Append to immutable attempts history
            attempt_id = f"att_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO analysis_chunk_attempts (
                    attempt_id, chunk_record_id, analysis_id, candidate_id,
                    snapshot_id, snapshot_checksum, chunk_index, total_chunks,
                    chunk_hash, provider, model, schema_version, prompt_version,
                    status, created_at, completed_at, input_tokens, output_tokens,
                    cost_estimate, raw_response, proposed_fields_json, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    attempt_id,
                    record.chunk_record_id,
                    record.analysis_id,
                    record.candidate_id,
                    record.snapshot_id,
                    record.snapshot_checksum,
                    record.chunk_index,
                    record.total_chunks,
                    record.chunk_hash,
                    record.provider,
                    record.model,
                    record.schema_version,
                    record.prompt_version,
                    record.status,
                    record.created_at,
                    record.completed_at,
                    record.input_tokens,
                    record.output_tokens,
                    record.cost_estimate,
                    record.raw_response,
                    json.dumps(record.proposed_fields, ensure_ascii=False),
                    record.error_message,
                ),
            )
            conn.commit()

    def list_chunk_attempts(
        self,
        candidate_id: str,
        snapshot_id: Optional[str] = None,
        chunk_hash: Optional[str] = None,
    ) -> List[AnalysisChunkAttemptRecord]:
        """Retrieve audit history of chunk attempts."""
        with self._get_connection() as conn:
            query = "SELECT * FROM analysis_chunk_attempts WHERE candidate_id = ?"
            params: List[Any] = [candidate_id]
            if snapshot_id:
                query += " AND snapshot_id = ?"
                params.append(snapshot_id)
            if chunk_hash:
                query += " AND chunk_hash = ?"
                params.append(chunk_hash)
            query += " ORDER BY created_at ASC;"
            rows = conn.execute(query, tuple(params)).fetchall()
            attempts = []
            for r in rows:
                pf = {}
                if r["proposed_fields_json"]:
                    try:
                        pf = json.loads(r["proposed_fields_json"])
                    except Exception:
                        pass
                attempts.append(
                    AnalysisChunkAttemptRecord(
                        attempt_id=r["attempt_id"],
                        chunk_record_id=r["chunk_record_id"],
                        analysis_id=r["analysis_id"],
                        candidate_id=r["candidate_id"],
                        snapshot_id=r["snapshot_id"],
                        snapshot_checksum=r["snapshot_checksum"],
                        chunk_index=r["chunk_index"],
                        total_chunks=r["total_chunks"],
                        chunk_hash=r["chunk_hash"],
                        provider=r["provider"],
                        model=r["model"],
                        schema_version=r["schema_version"],
                        prompt_version=r["prompt_version"],
                        status=r["status"],
                        created_at=r["created_at"],
                        completed_at=r["completed_at"],
                        input_tokens=r["input_tokens"],
                        output_tokens=r["output_tokens"],
                        cost_estimate=r["cost_estimate"],
                        raw_response=r["raw_response"],
                        proposed_fields=pf,
                        error_message=r["error_message"],
                    )
                )
            return attempts

    def get_chunk_checkpoints(
        self,
        candidate_id: str,
        snapshot_id: str,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        schema_version: Optional[str] = None,
        prompt_version: Optional[str] = None,
        snapshot_checksum: Optional[str] = None,
    ) -> List[AnalysisChunkRecord]:
        """Retrieve chunk checkpoints for candidate and snapshot, matching extraction contract."""
        with self._get_connection() as conn:
            query = "SELECT * FROM analysis_chunk_checkpoints WHERE candidate_id = ? AND snapshot_id = ?"
            params: List[Any] = [candidate_id, snapshot_id]
            if provider:
                query += " AND provider = ?"
                params.append(provider)
            if model:
                query += " AND model = ?"
                params.append(model)
            if schema_version:
                query += " AND schema_version = ?"
                params.append(schema_version)
            if prompt_version:
                query += " AND prompt_version = ?"
                params.append(prompt_version)
            if snapshot_checksum:
                query += " AND snapshot_checksum = ?"
                params.append(snapshot_checksum)
            query += " ORDER BY chunk_index ASC;"
            rows = conn.execute(query, tuple(params)).fetchall()
            return [self._row_to_chunk_record(r) for r in rows]

    def get_chunk_checkpoint_by_hash(
        self,
        candidate_id: str,
        snapshot_id: str,
        chunk_hash: str,
        model: str,
        provider: Optional[str] = None,
        schema_version: Optional[str] = None,
        prompt_version: Optional[str] = None,
        snapshot_checksum: Optional[str] = None,
        chunk_index: Optional[int] = None,
        request_fingerprint: Optional[str] = None,
    ) -> Optional[AnalysisChunkRecord]:
        """Retrieve a specific chunk checkpoint matching full contract identity."""
        with self._get_connection() as conn:
            query = "SELECT * FROM analysis_chunk_checkpoints WHERE candidate_id = ? AND snapshot_id = ? AND chunk_hash = ? AND model = ?"
            params: List[Any] = [candidate_id, snapshot_id, chunk_hash, model]
            if provider:
                query += " AND provider = ?"
                params.append(provider)
            if schema_version:
                query += " AND schema_version = ?"
                params.append(schema_version)
            if prompt_version:
                query += " AND prompt_version = ?"
                params.append(prompt_version)
            if snapshot_checksum:
                query += " AND snapshot_checksum = ?"
                params.append(snapshot_checksum)
            if request_fingerprint:
                query += " AND request_fingerprint = ?"
                params.append(request_fingerprint)
            if chunk_index is not None:
                query += " AND chunk_index = ?"
                params.append(chunk_index)
            query += " ORDER BY created_at DESC LIMIT 1;"
            row = conn.execute(query, tuple(params)).fetchone()
            if row:
                return self._row_to_chunk_record(row)
            return None

    def _row_to_chunk_record(self, row: sqlite3.Row) -> AnalysisChunkRecord:
        pf = {}
        if row["proposed_fields_json"]:
            try:
                pf = json.loads(row["proposed_fields_json"])
            except Exception:
                pass
        keys = set(row.keys())
        return AnalysisChunkRecord(
            chunk_record_id=row["chunk_record_id"],
            analysis_id=row["analysis_id"],
            candidate_id=row["candidate_id"],
            snapshot_id=row["snapshot_id"],
            snapshot_checksum=row["snapshot_checksum"],
            chunk_index=row["chunk_index"],
            total_chunks=row["total_chunks"],
            chunk_hash=row["chunk_hash"],
            provider=row["provider"],
            model=row["model"],
            schema_version=row["schema_version"],
            prompt_version=row["prompt_version"],
            status=row["status"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cost_estimate=row["cost_estimate"],
            raw_response=row["raw_response"],
            proposed_fields=pf,
            error_message=row["error_message"],
            cycle_id=row["cycle_id"] if "cycle_id" in keys else None,
            plan_id=row["plan_id"] if "plan_id" in keys else None,
            plan_version=row["plan_version"] if "plan_version" in keys else None,
            batch_stage=row["batch_stage"] if "batch_stage" in keys else None,
            selection_plan_fingerprint=row["selection_plan_fingerprint"] if "selection_plan_fingerprint" in keys else None,
            evidence_ids_json=row["evidence_ids_json"] if "evidence_ids_json" in keys else None,
            requested_fields_json=row["requested_fields_json"] if "requested_fields_json" in keys else None,
            transport=row["transport"] if "transport" in keys else None,
            task_version=row["task_version"] if "task_version" in keys else None,
            knowledge_provenance=row["knowledge_provenance"] if "knowledge_provenance" in keys else None,
            pricing_version=row["pricing_version"] if "pricing_version" in keys else None,
            request_fingerprint=row["request_fingerprint"] if "request_fingerprint" in keys else None,
        )

    def save_analysis_record(self, record: CompanyAnalysisRecord) -> None:
        """Persist an LLM analysis record linked to a snapshot."""
        with self._get_connection() as conn:
            self._ensure_commit_columns(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO company_analysis_records (
                    analysis_id, candidate_id, snapshot_id, provider, model,
                    created_at, status, proposed_fields_json, raw_response_text,
                    input_tokens, output_tokens, cost_estimate, diagnostic_info,
                    analyzed_pages_count, chunks_count, omitted_pages_count,
                    provider_calls_count, omitted_pages_reasons_json,
                    cycle_id, budget_level, authorized_cap_micro_usd,
                    research_commit_id, plan_id, batch_stage, research_mode,
                    transport, operator_id, selection_plan_fingerprint,
                    request_fingerprint, knowledge_version, vocabulary_version,
                    pricing_version, snapshot_checksum, requested_fields_json,
                    planned_evidence_ids_json, dispatched_evidence_ids_json,
                    dispatched_urls_json, selected_not_dispatched_ids_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.analysis_id,
                    record.candidate_id,
                    record.snapshot_id,
                    record.provider,
                    record.model,
                    record.created_at,
                    record.status,
                    json.dumps(record.proposed_fields, ensure_ascii=False),
                    record.raw_response_text,
                    record.input_tokens,
                    record.output_tokens,
                    record.cost_estimate,
                    record.diagnostic_info,
                    record.analyzed_pages_count,
                    record.chunks_count,
                    record.omitted_pages_count,
                    record.provider_calls_count,
                    json.dumps(record.omitted_pages_reasons, ensure_ascii=False),
                    record.cycle_id,
                    record.budget_level,
                    record.authorized_cap_micro_usd,
                    record.research_commit_id,
                    record.plan_id,
                    record.batch_stage,
                    record.research_mode,
                    record.transport,
                    record.operator_id,
                    record.selection_plan_fingerprint,
                    record.request_fingerprint,
                    record.knowledge_version,
                    record.vocabulary_version,
                    record.pricing_version,
                    record.snapshot_checksum,
                    json.dumps(record.requested_fields, ensure_ascii=False) if record.requested_fields else None,
                    json.dumps(record.planned_evidence_ids, ensure_ascii=False) if record.planned_evidence_ids else None,
                    json.dumps(record.dispatched_evidence_ids, ensure_ascii=False) if record.dispatched_evidence_ids else None,
                    json.dumps(record.dispatched_urls, ensure_ascii=False) if record.dispatched_urls else None,
                    json.dumps(record.selected_not_dispatched_ids, ensure_ascii=False) if record.selected_not_dispatched_ids else None,
                ),
            )
            conn.commit()

    def _ensure_commit_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotent additive migration for PHASE-02E Research Commit traceability columns."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
        add_cols = (
            ("research_commit_id", "TEXT"),
            ("plan_id", "TEXT"),
            ("batch_stage", "TEXT"),
            ("research_mode", "TEXT"),
            ("transport", "TEXT"),
            ("operator_id", "TEXT"),
            ("selection_plan_fingerprint", "TEXT"),
            ("request_fingerprint", "TEXT"),
            ("knowledge_version", "TEXT"),
            ("vocabulary_version", "TEXT"),
            ("pricing_version", "TEXT"),
            ("snapshot_checksum", "TEXT"),
            ("requested_fields_json", "TEXT"),
            ("planned_evidence_ids_json", "TEXT"),
            ("dispatched_evidence_ids_json", "TEXT"),
            ("dispatched_urls_json", "TEXT"),
            ("selected_not_dispatched_ids_json", "TEXT"),
        )
        for cname, ctype in add_cols:
            if cname not in cols:
                conn.execute(f"ALTER TABLE company_analysis_records ADD COLUMN {cname} {ctype};")

    def _ensure_incremental_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotent additive migration for PHASE-02D-01 checkpoint identity columns."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(analysis_chunk_checkpoints);").fetchall()}
        add_cols = (
            ("cycle_id", "TEXT"),
            ("plan_id", "TEXT"),
            ("plan_version", "TEXT"),
            ("batch_stage", "TEXT"),
            ("selection_plan_fingerprint", "TEXT"),
            ("evidence_ids_json", "TEXT"),
            ("requested_fields_json", "TEXT"),
            ("transport", "TEXT"),
            ("task_version", "TEXT"),
            ("knowledge_provenance", "TEXT"),
            ("pricing_version", "TEXT"),
            ("request_fingerprint", "TEXT"),
        )
        for cname, ctype in add_cols:
            if cname not in cols:
                conn.execute(f"ALTER TABLE analysis_chunk_checkpoints ADD COLUMN {cname} {ctype};")

    def save_research_plan(
        self,
        *,
        plan_id: Optional[str] = None,
        plan_version: str,
        candidate_id: str,
        cycle_id: Optional[str],
        snapshot_id: str,
        snapshot_checksum: str,
        stage: str,
        research_mode: str,
        target_fields: List[str],
        initial_evidence_ids: List[str],
        supplementary_evidence_ids: List[str],
        analyzed_evidence_ids: List[str],
        selection_plan_fingerprint: str,
        provider: str,
        model: str,
        transport: Optional[str] = None,
        pricing_version: Optional[str] = None,
        knowledge_provenance: Optional[str] = None,
        vocabulary_version: Optional[str] = None,
        status: str = "ACTIVE",
    ) -> Dict[str, Any]:
        pid = plan_id or f"rplan_{uuid.uuid4().hex[:14]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO research_plans (
                    plan_id, plan_version, candidate_id, cycle_id, snapshot_id, snapshot_checksum,
                    stage, research_mode, target_fields_json, initial_evidence_ids_json,
                    supplementary_evidence_ids_json, analyzed_evidence_ids_json,
                    selection_plan_fingerprint, provider, model, transport, pricing_version,
                    knowledge_provenance, vocabulary_version, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET
                    stage = excluded.stage,
                    research_mode = excluded.research_mode,
                    target_fields_json = excluded.target_fields_json,
                    initial_evidence_ids_json = excluded.initial_evidence_ids_json,
                    supplementary_evidence_ids_json = excluded.supplementary_evidence_ids_json,
                    analyzed_evidence_ids_json = excluded.analyzed_evidence_ids_json,
                    selection_plan_fingerprint = excluded.selection_plan_fingerprint,
                    provider = excluded.provider,
                    model = excluded.model,
                    transport = excluded.transport,
                    pricing_version = excluded.pricing_version,
                    status = excluded.status,
                    updated_at = excluded.updated_at;
                """,
                (
                    pid, plan_version, candidate_id, cycle_id, snapshot_id, snapshot_checksum,
                    stage, research_mode,
                    json.dumps(list(target_fields)),
                    json.dumps(list(initial_evidence_ids)),
                    json.dumps(list(supplementary_evidence_ids)),
                    json.dumps(list(analyzed_evidence_ids)),
                    selection_plan_fingerprint, provider, model, transport, pricing_version,
                    knowledge_provenance, vocabulary_version, status, now_iso, now_iso,
                ),
            )
            conn.commit()
        return {
            "plan_id": pid,
            "plan_version": plan_version,
            "candidate_id": candidate_id,
            "cycle_id": cycle_id,
            "snapshot_id": snapshot_id,
            "stage": stage,
            "research_mode": research_mode,
            "initial_evidence_ids": list(initial_evidence_ids),
            "supplementary_evidence_ids": list(supplementary_evidence_ids),
            "analyzed_evidence_ids": list(analyzed_evidence_ids),
            "status": status,
        }

    def get_active_research_plan(self, candidate_id: str, snapshot_id: str) -> Optional[Dict[str, Any]]:
        """Read-only lookup of the latest incremental research plan for (candidate_id, snapshot_id)."""
        if not self.db_path.exists():
            return None
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='research_plans';"
            ).fetchone()
            if not tbl:
                return None
            row = conn.execute(
                """
                SELECT * FROM research_plans
                WHERE candidate_id = ? AND snapshot_id = ?
                ORDER BY updated_at DESC LIMIT 1;
                """,
                (candidate_id, snapshot_id),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        for k in ("target_fields_json", "initial_evidence_ids_json", "supplementary_evidence_ids_json", "analyzed_evidence_ids_json"):
            short_k = k[:-5]
            try:
                d[short_k] = json.loads(d.get(k) or "[]")
            except Exception:
                d[short_k] = []
        return d

    def list_completed_chunks_for_snapshot(
        self,
        *,
        candidate_id: str,
        snapshot_id: str,
        snapshot_checksum: str,
        schema_version: str,
        prompt_version: str,
    ) -> List[AnalysisChunkRecord]:
        """STAB-05C-FIN: List all verified COMPLETED chunks for a snapshot across providers for manual continuation."""
        if not self.db_path.exists():
            return []
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM analysis_chunk_checkpoints
                WHERE candidate_id = ? AND snapshot_id = ? AND snapshot_checksum = ?
                  AND schema_version = ? AND prompt_version = ? AND UPPER(status) = 'COMPLETED'
                ORDER BY chunk_index ASC, completed_at DESC;
                """,
                (candidate_id, snapshot_id, snapshot_checksum, schema_version, prompt_version),
            ).fetchall()
        out: List[AnalysisChunkRecord] = []
        for row in rows:
            d = dict(row)
            try:
                pf = json.loads(d.get("proposed_fields_json") or "{}")
            except Exception:
                pf = {}
            out.append(
                AnalysisChunkRecord(
                    chunk_record_id=d["chunk_record_id"],
                    analysis_id=d["analysis_id"],
                    candidate_id=d["candidate_id"],
                    snapshot_id=d["snapshot_id"],
                    snapshot_checksum=d["snapshot_checksum"],
                    chunk_index=int(d["chunk_index"]),
                    total_chunks=int(d["total_chunks"]),
                    chunk_hash=d["chunk_hash"],
                    provider=d["provider"],
                    model=d["model"],
                    schema_version=d["schema_version"],
                    prompt_version=d["prompt_version"],
                    status=d["status"],
                    created_at=d["created_at"],
                    completed_at=d.get("completed_at"),
                    input_tokens=d.get("input_tokens"),
                    output_tokens=d.get("output_tokens"),
                    cost_estimate=d.get("cost_estimate"),
                    raw_response=d.get("raw_response"),
                    proposed_fields=pf,
                    error_message=d.get("error_message"),
                    evidence_ids_json=d.get("evidence_ids_json"),
                    request_fingerprint=d.get("request_fingerprint"),
                )
            )
        return out

    def resolve_verified_analyzed_evidence(
        self,
        candidate_id: str,
        snapshot_id: str,
        *,
        snapshot_pages: Optional[Sequence[Any]] = None,
        plan_id: Optional[str] = None,
        research_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        PRE-01 / STAB-05C-FIN Section 8: Authoritative, strictly read-only completed-evidence resolver.
        Derives verified analyzed evidence IDs from actual COMPLETED chunks and
        successful analysis records scoped strictly to (candidate_id, snapshot_id)
        and optionally filtered by plan_id / research_mode so multiple plans or distinct
        analysis intents on the same snapshot are never incorrectly conflated.
        """
        result: Dict[str, Any] = {
            "verified_evidence_ids": [],
            "verified_count": 0,
            "completed_chunks_count": 0,
            "completed_chunks_missing_provenance": 0,
            "successful_analyses_count": 0,
            "max_recorded_analyzed_pages": 0,
            "stale_legacy_ids_ignored": [],
            "has_stale_legacy_plan_ids": False,
            "verification_status": "VERIFIED_EMPTY",
            "plan_id_scope": plan_id,
            "research_mode_scope": (research_mode or "").strip().upper() or None,
        }
        if not self.db_path.exists():
            return result

        valid_snap_ev_ids: Optional[set] = None
        if snapshot_pages is not None:
            valid_snap_ev_ids = {
                str(getattr(p, "evidence_id", "")).strip()
                for p in snapshot_pages
                if getattr(p, "evidence_id", None)
            }

        eff_mode_scope = (research_mode or "").strip().upper() or None

        with self._get_connection() as conn:
            tbls = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table';"
                ).fetchall()
            }

            # Optional plan/mode scoping: restrict to analysis_ids matching research_mode if requested
            allowed_analysis_ids: Optional[set] = None
            if eff_mode_scope and "company_analysis_records" in tbls:
                an_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
                if "research_mode" in an_cols:
                    mode_rows = conn.execute(
                        """
                        SELECT analysis_id FROM company_analysis_records
                        WHERE candidate_id = ? AND snapshot_id = ?
                          AND (UPPER(COALESCE(research_mode, 'MISSING_FIELDS')) = ?);
                        """,
                        (candidate_id, snapshot_id, eff_mode_scope),
                    ).fetchall()
                    allowed_analysis_ids = {r["analysis_id"] for r in mode_rows}

            completed_ev_ids: List[str] = []
            seen_ev: set = set()
            completed_chunks_count = 0
            completed_missing_prov = 0

            if "analysis_chunk_checkpoints" in tbls:
                chk_cols = {
                    r[1]
                    for r in conn.execute(
                        "PRAGMA table_info(analysis_chunk_checkpoints);"
                    ).fetchall()
                }
                has_ev_col = "evidence_ids_json" in chk_cols
                sel_sql = (
                    "SELECT chunk_record_id, analysis_id, status, evidence_ids_json FROM analysis_chunk_checkpoints "
                    if has_ev_col
                    else "SELECT chunk_record_id, analysis_id, status, NULL AS evidence_ids_json FROM analysis_chunk_checkpoints "
                )
                rows = conn.execute(
                    sel_sql
                    + "WHERE candidate_id = ? AND snapshot_id = ? AND UPPER(status) = 'COMPLETED' "
                    + "ORDER BY chunk_index ASC, created_at ASC;",
                    (candidate_id, snapshot_id),
                ).fetchall()
                for row in rows:
                    if allowed_analysis_ids is not None and row["analysis_id"] not in allowed_analysis_ids:
                        continue
                    completed_chunks_count += 1
                    raw_ev = row["evidence_ids_json"]
                    parsed_ev: List[str] = []
                    if raw_ev:
                        try:
                            val = json.loads(raw_ev)
                            if isinstance(val, list):
                                parsed_ev = [str(x).strip() for x in val if str(x).strip()]
                        except Exception:
                            parsed_ev = []
                    if not parsed_ev:
                        completed_missing_prov += 1
                    else:
                        for ev_id in parsed_ev:
                            if valid_snap_ev_ids is not None and ev_id not in valid_snap_ev_ids:
                                continue
                            if ev_id not in seen_ev:
                                seen_ev.add(ev_id)
                                completed_ev_ids.append(ev_id)

            successful_analyses_count = 0
            max_recorded_analyzed_pages = 0
            if "company_analysis_records" in tbls:
                if allowed_analysis_ids is not None:
                    if allowed_analysis_ids:
                        ph = ",".join("?" for _ in allowed_analysis_ids)
                        an_row = conn.execute(
                            f"""
                            SELECT COUNT(*) AS cnt, COALESCE(MAX(analyzed_pages_count), 0) AS max_pages
                            FROM company_analysis_records
                            WHERE analysis_id IN ({ph})
                              AND UPPER(status) IN ('SUCCESS', 'COMPLETED', 'PARTIAL_SUCCESS');
                            """,
                            list(allowed_analysis_ids),
                        ).fetchone()
                    else:
                        an_row = None
                else:
                    an_row = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt, COALESCE(MAX(analyzed_pages_count), 0) AS max_pages
                        FROM company_analysis_records
                        WHERE candidate_id = ? AND snapshot_id = ?
                          AND UPPER(status) IN ('SUCCESS', 'COMPLETED', 'PARTIAL_SUCCESS');
                        """,
                        (candidate_id, snapshot_id),
                    ).fetchone()
                if an_row:
                    successful_analyses_count = int(an_row["cnt"] or 0)
                    max_recorded_analyzed_pages = int(an_row["max_pages"] or 0)

        active_plan = self.get_active_research_plan(candidate_id, snapshot_id)
        if plan_id and active_plan and active_plan.get("plan_id") != plan_id:
            active_plan = None
        legacy_plan_ids = [
            str(x).strip()
            for x in ((active_plan or {}).get("analyzed_evidence_ids") or [])
            if str(x).strip()
        ]
        if valid_snap_ev_ids is not None:
            legacy_plan_ids = [x for x in legacy_plan_ids if x in valid_snap_ev_ids]

        result["completed_chunks_count"] = completed_chunks_count
        result["completed_chunks_missing_provenance"] = completed_missing_prov
        result["successful_analyses_count"] = successful_analyses_count
        result["max_recorded_analyzed_pages"] = max_recorded_analyzed_pages

        # Case 1: Zero completed chunks AND zero successful analyses -> strictly 0 analyzed!
        if completed_chunks_count == 0 and successful_analyses_count == 0:
            result["verified_evidence_ids"] = []
            result["verified_count"] = 0
            result["verification_status"] = "VERIFIED_EMPTY"
            if legacy_plan_ids:
                result["stale_legacy_ids_ignored"] = list(dict.fromkeys(legacy_plan_ids))
                result["has_stale_legacy_plan_ids"] = True
            return result

        # Case 2: Completed chunks carry explicit evidence_ids_json provenance
        if completed_ev_ids:
            result["verified_evidence_ids"] = completed_ev_ids
            result["verified_count"] = len(completed_ev_ids)
            result["verification_status"] = (
                "VERIFIED_FROM_CHUNKS_PARTIAL_LEGACY"
                if completed_missing_prov > 0
                else "VERIFIED_FROM_CHUNKS"
            )
            stale = [x for x in dict.fromkeys(legacy_plan_ids) if x not in seen_ev]
            if stale and completed_missing_prov == 0:
                result["stale_legacy_ids_ignored"] = stale
                result["has_stale_legacy_plan_ids"] = True
            return result

        # Case 3: Historical successful analysis exists, but legacy completed chunks lack evidence_ids_json
        if successful_analyses_count > 0 and max_recorded_analyzed_pages > 0 and legacy_plan_ids:
            dedup_legacy = list(dict.fromkeys(legacy_plan_ids))[:max_recorded_analyzed_pages]
            result["verified_evidence_ids"] = dedup_legacy
            result["verified_count"] = len(dedup_legacy)
            result["verification_status"] = "LEGACY_INFERRED_FROM_SUCCESS"
            return result

        # Case 4: Completed chunk(s) or success record exist without verifiable evidence ID provenance
        # Do NOT fabricate evidence IDs; label transparently as UNVERIFIED_LEGACY_PROVENANCE.
        result["verified_evidence_ids"] = []
        result["verified_count"] = 0
        result["verification_status"] = "UNVERIFIED_LEGACY_PROVENANCE"
        return result

    def save_provider_field_proposals(self, proposals: List[Dict[str, Any]]) -> None:
        """Persist immutable provider-specific field proposals (never auto-approves)."""
        if not proposals:
            return
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            for p in proposals:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO provider_field_proposals (
                        proposal_id, candidate_id, snapshot_id, analysis_id, chunk_record_id,
                        field_name, proposed_value, provider, model, transport,
                        source_url, evidence_excerpt, source_content_sha256,
                        evidence_strength, task_mode, validation_status,
                        verification_outcome, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        p.get("proposal_id") or f"pfp_{uuid.uuid4().hex[:14]}",
                        p["candidate_id"],
                        p["snapshot_id"],
                        p["analysis_id"],
                        p.get("chunk_record_id"),
                        p["field_name"],
                        p.get("proposed_value"),
                        p["provider"],
                        p["model"],
                        p.get("transport"),
                        p.get("source_url"),
                        p.get("evidence_excerpt"),
                        p.get("source_content_sha256"),
                        p.get("evidence_strength") or "MODERATE",
                        p.get("task_mode") or "FULL_RESEARCH",
                        p.get("validation_status") or "VALID",
                        p.get("verification_outcome"),
                        p.get("created_at") or datetime.now(timezone.utc).isoformat(),
                    ),
                )
            conn.commit()

    def list_provider_field_proposals(
        self,
        candidate_id: str,
        snapshot_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Read-only retrieval of provider-specific field proposals (zero DB mutations)."""
        if not self.db_path.exists():
            return []
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_field_proposals';"
            ).fetchone()
            if not tbl:
                return []
            if snapshot_id:
                rows = conn.execute(
                    """
                    SELECT * FROM provider_field_proposals
                    WHERE candidate_id = ? AND snapshot_id = ?
                    ORDER BY created_at DESC;
                    """,
                    (candidate_id, snapshot_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM provider_field_proposals
                    WHERE candidate_id = ?
                    ORDER BY created_at DESC;
                    """,
                    (candidate_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_provider_field_proposal_by_id(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        if not self.db_path.exists():
            return None
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_field_proposals';"
            ).fetchone()
            if not tbl:
                return None
            row = conn.execute(
                "SELECT * FROM provider_field_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
        return dict(row) if row else None

    def save_qualification_assessment(
        self,
        *,
        candidate_id: str,
        snapshot_id: Optional[str],
        snapshot_checksum: Optional[str],
        canonical_domain: str,
        evidence_fingerprint: str,
        knowledge_version: Optional[str],
        strategy_version: Optional[str],
        vocabulary_version: Optional[str],
        assessment_dict: Dict[str, Any],
        evaluated_by: str = "system",
        operator_review_status: str = "UNREVIEWED",
    ) -> Dict[str, Any]:
        """
        Idempotently persist a qualification assessment.
        - Identical (evidence_fingerprint, knowledge_version, strategy_version, vocabulary_version)
          returns the existing assessment without creating a duplicate version.
        - Changed evidence or policy marks prior assessments STALE (preserving them)
          and increments assessment_version.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            latest = conn.execute(
                """
                SELECT * FROM company_qualification_assessments
                WHERE candidate_id = ?
                ORDER BY assessment_version DESC, created_at DESC
                LIMIT 1;
                """,
                (candidate_id,),
            ).fetchone()
            if latest and (
                latest["evidence_fingerprint"] == evidence_fingerprint
                and (latest["knowledge_version"] or "") == (knowledge_version or "")
                and (latest["strategy_version"] or "") == (strategy_version or "")
                and (latest["vocabulary_version"] or "") == (vocabulary_version or "")
                and latest["assessment_status"] != "STALE"
            ):
                conn.commit()
                d = dict(latest)
                d["assessment"] = json.loads(d["assessment_json"])
                d["idempotent_reused"] = True
                return d

            next_ver = (int(latest["assessment_version"]) + 1) if latest else 1
            if latest:
                conn.execute(
                    """
                    UPDATE company_qualification_assessments
                    SET assessment_status = 'STALE'
                    WHERE candidate_id = ? AND assessment_status != 'STALE';
                    """,
                    (candidate_id,),
                )

            has_sufficient = bool(
                assessment_dict.get("evidence_confidence", 0.0) > 0.0
                and (assessment_dict.get("company_type") or "unknown") != "unknown"
            )
            status_val = "EVALUATED" if has_sufficient else "INSUFFICIENT_EVIDENCE"
            if operator_review_status == "OPERATOR_REVIEWED":
                status_val = "OPERATOR_REVIEWED"

            aid = f"qual_{uuid.uuid4().hex[:14]}"
            conn.execute(
                """
                INSERT INTO company_qualification_assessments (
                    assessment_id, assessment_version, candidate_id, snapshot_id, snapshot_checksum,
                    canonical_domain, evidence_fingerprint, knowledge_version, strategy_version,
                    vocabulary_version, assessment_status, company_type, company_tier,
                    strategic_relevance_score, strategic_fit_band, priority_recommendation,
                    evidence_confidence, evidence_coverage, assessment_json,
                    operator_review_status, evaluated_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    aid,
                    next_ver,
                    candidate_id,
                    snapshot_id,
                    snapshot_checksum,
                    canonical_domain,
                    evidence_fingerprint,
                    knowledge_version,
                    strategy_version,
                    vocabulary_version,
                    status_val,
                    str(assessment_dict.get("company_type") or "unknown"),
                    str(assessment_dict.get("company_tier") or "unknown"),
                    float(assessment_dict.get("strategic_relevance_score") or 0.0),
                    str(assessment_dict.get("strategic_fit_band") or "low"),
                    str(assessment_dict.get("priority_recommendation") or "UNASSIGNED"),
                    float(assessment_dict.get("evidence_confidence") or 0.0),
                    float(assessment_dict.get("evidence_coverage") or 0.0),
                    json.dumps(assessment_dict, ensure_ascii=False),
                    operator_review_status,
                    evaluated_by,
                    now_iso,
                ),
            )
            conn.commit()
        return {
            "assessment_id": aid,
            "assessment_version": next_ver,
            "candidate_id": candidate_id,
            "snapshot_id": snapshot_id,
            "assessment_status": status_val,
            "company_type": str(assessment_dict.get("company_type") or "unknown"),
            "company_tier": str(assessment_dict.get("company_tier") or "unknown"),
            "strategic_relevance_score": float(assessment_dict.get("strategic_relevance_score") or 0.0),
            "strategic_fit_band": str(assessment_dict.get("strategic_fit_band") or "low"),
            "priority_recommendation": str(assessment_dict.get("priority_recommendation") or "UNASSIGNED"),
            "assessment": assessment_dict,
            "idempotent_reused": False,
        }

    def get_latest_qualification_assessment(
        self,
        candidate_id: str,
        *,
        current_snapshot_checksum: Optional[str] = None,
        current_domain: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read-only lookup of the latest qualification assessment (zero DB mutations)."""
        if not self.db_path.exists():
            return None
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='company_qualification_assessments';"
            ).fetchone()
            if not tbl:
                return None
            row = conn.execute(
                """
                SELECT * FROM company_qualification_assessments
                WHERE candidate_id = ?
                ORDER BY assessment_version DESC, created_at DESC
                LIMIT 1;
                """,
                (candidate_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["assessment"] = json.loads(d.get("assessment_json") or "{}")
        except Exception:
            d["assessment"] = {}
        is_stale = d["assessment_status"] == "STALE"
        if current_snapshot_checksum and d.get("snapshot_checksum") and d["snapshot_checksum"] != current_snapshot_checksum:
            is_stale = True
        if current_domain and d.get("canonical_domain") and d["canonical_domain"].lower() != current_domain.lower():
            is_stale = True
        d["effective_status"] = "STALE" if is_stale else d["assessment_status"]
        return d

    def get_analysis_by_id(self, analysis_id: str) -> Optional[CompanyAnalysisRecord]:
        """Retrieve an analysis record by its ID."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM company_analysis_records WHERE analysis_id = ?;",
                (analysis_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_analysis(row)

    def get_latest_analysis(
        self,
        candidate_id: str,
        snapshot_id: Optional[str] = None
    ) -> Optional[CompanyAnalysisRecord]:
        """Retrieve the most recent analysis record for a candidate (optionally filtered by snapshot)."""
        with self._get_connection() as conn:
            if snapshot_id:
                row = conn.execute(
                    """
                    SELECT * FROM company_analysis_records
                    WHERE candidate_id = ? AND snapshot_id = ?
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (candidate_id, snapshot_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM company_analysis_records
                    WHERE candidate_id = ?
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (candidate_id,),
                ).fetchone()

            if not row:
                return None
            return self._row_to_analysis(row)

    def get_latest_successful_analysis(
        self,
        candidate_id: str,
        snapshot_id: Optional[str] = None
    ) -> Optional[CompanyAnalysisRecord]:
        """Retrieve the most recent successful analysis record for a candidate."""
        with self._get_connection() as conn:
            if snapshot_id:
                row = conn.execute(
                    """
                    SELECT * FROM company_analysis_records
                    WHERE candidate_id = ? AND snapshot_id = ? AND status = 'SUCCESS'
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (candidate_id, snapshot_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM company_analysis_records
                    WHERE candidate_id = ? AND status = 'SUCCESS'
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (candidate_id,),
                ).fetchone()

            if not row:
                return None
            return self._row_to_analysis(row)

    def list_analyses_for_candidate(self, candidate_id: str) -> List[CompanyAnalysisRecord]:
        """List all historical analysis records for a candidate."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM company_analysis_records
                WHERE candidate_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id,),
            ).fetchall()
            return [self._row_to_analysis(r) for r in rows]

    def _row_to_analysis(self, row: sqlite3.Row) -> CompanyAnalysisRecord:
        proposed = {}
        if row["proposed_fields_json"]:
            try:
                proposed = json.loads(row["proposed_fields_json"])
            except Exception:
                pass

        row_keys = row.keys()
        omitted_reasons = {}
        if "omitted_pages_reasons_json" in row_keys and row["omitted_pages_reasons_json"]:
            try:
                omitted_reasons = json.loads(row["omitted_pages_reasons_json"])
            except Exception:
                pass

        return CompanyAnalysisRecord(
            analysis_id=row["analysis_id"],
            candidate_id=row["candidate_id"],
            snapshot_id=row["snapshot_id"],
            provider=row["provider"],
            model=row["model"],
            created_at=row["created_at"],
            status=row["status"],
            proposed_fields=proposed,
            raw_response_text=row["raw_response_text"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cost_estimate=row["cost_estimate"],
            diagnostic_info=row["diagnostic_info"],
            analyzed_pages_count=row["analyzed_pages_count"] if "analyzed_pages_count" in row_keys and row["analyzed_pages_count"] is not None else 0,
            chunks_count=row["chunks_count"] if "chunks_count" in row_keys and row["chunks_count"] is not None else 0,
            omitted_pages_count=row["omitted_pages_count"] if "omitted_pages_count" in row_keys and row["omitted_pages_count"] is not None else 0,
            provider_calls_count=row["provider_calls_count"] if "provider_calls_count" in row_keys and row["provider_calls_count"] is not None else 0,
            omitted_pages_reasons=omitted_reasons,
            cycle_id=row["cycle_id"] if "cycle_id" in row_keys else None,
            budget_level=row["budget_level"] if "budget_level" in row_keys else None,
            authorized_cap_micro_usd=row["authorized_cap_micro_usd"] if "authorized_cap_micro_usd" in row_keys else None,
        )

    def get_storage_stats(self) -> Dict[str, Any]:
        """Report SQLite file size and record counts for disk accounting."""
        size_bytes = 0
        if self.db_path.exists():
            size_bytes = self.db_path.stat().st_size

        with self._get_connection() as conn:
            snap_count = conn.execute("SELECT COUNT(*) FROM research_snapshots;").fetchone()[0]
            page_count = conn.execute("SELECT COUNT(*) FROM page_evidences;").fetchone()[0]

        return {
            "db_path": str(self.db_path),
            "db_size_bytes": size_bytes,
            "db_size_kb": round(size_bytes / 1024, 2),
            "snapshot_count": snap_count,
            "page_evidence_count": page_count,
        }

    def _build_snapshot_from_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        load_raw_html: bool = False
    ) -> ResearchSnapshot:
        sid = row["snapshot_id"]
        page_rows = conn.execute(
            """
            SELECT * FROM page_evidences
            WHERE snapshot_id = ?
            ORDER BY page_order ASC;
            """,
            (sid,),
        ).fetchall()

        pages = []
        for pr in page_rows:
            raw_html_val = None
            if load_raw_html and pr["compressed_raw_html"]:
                try:
                    raw_html_val = gzip.decompress(pr["compressed_raw_html"]).decode("utf-8", errors="replace")
                except Exception as e:
                    logger.warning(f"Failed to decompress raw HTML for {pr['evidence_id']}: {e}")

            links_list = []
            if pr["links_json"]:
                try:
                    links_list = json.loads(pr["links_json"])
                except Exception:
                    pass

            forms_list = []
            if pr["forms_json"]:
                try:
                    forms_list = json.loads(pr["forms_json"])
                except Exception:
                    pass

            structured_list = []
            if pr["structured_data_json"]:
                try:
                    structured_list = json.loads(pr["structured_data_json"])
                except Exception:
                    pass

            pr_keys = set(pr.keys())
            eq_json_val = None
            if "extraction_quality_json" in pr_keys and pr["extraction_quality_json"]:
                try:
                    eq_json_val = json.loads(pr["extraction_quality_json"])
                except Exception:
                    eq_json_val = None

            pages.append(
                PageEvidence(
                    snapshot_id=sid,
                    evidence_id=pr["evidence_id"],
                    requested_url=pr["requested_url"],
                    resolved_url=pr["resolved_url"],
                    page_type=pr["page_type"],
                    http_status=pr["http_status"],
                    retrieval_status=pr["retrieval_status"],
                    retrieved_at=pr["retrieved_at"],
                    title=pr["title"],
                    meta_description=pr["meta_description"],
                    content_sha256=pr["content_sha256"],
                    cleaned_text=pr["cleaned_text"],
                    raw_html=raw_html_val,
                    links=links_list,
                    forms=forms_list,
                    structured_data=structured_list,
                    error_message=pr["error_message"],
                    extraction_quality_status=pr["extraction_quality_status"] if "extraction_quality_status" in pr_keys else None,
                    extraction_quality_json=eq_json_val,
                    body_content_sha256=pr["body_content_sha256"] if "body_content_sha256" in pr_keys else None,
                    raw_response_sha256=pr["raw_response_sha256"] if "raw_response_sha256" in pr_keys else None,
                )
            )

        parent_sid = None
        try:
            lineage_row = conn.execute(
                """
                SELECT parent_snapshot_id FROM crawl_continuation_runs
                WHERE result_snapshot_id = ? AND parent_snapshot_id IS NOT NULL
                ORDER BY started_at DESC
                LIMIT 1;
                """,
                (sid,),
            ).fetchone()
            if lineage_row:
                parent_sid = lineage_row["parent_snapshot_id"]
        except Exception:
            parent_sid = None

        return ResearchSnapshot(
            snapshot_id=row["snapshot_id"],
            candidate_id=row["candidate_id"],
            canonical_domain=row["canonical_domain"],
            company_name=row["company_name"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            crawler_version=row["crawler_version"],
            parser_version=row["parser_version"],
            dataset_schema_version=row["dataset_schema_version"],
            research_status=row["research_status"],
            pages_attempted=row["pages_attempted"],
            pages_succeeded=row["pages_succeeded"],
            content_checksum=row["content_checksum"],
            diagnostic_info=row["diagnostic_info"],
            pages=pages,
            parent_snapshot_id=parent_sid,
        )

    # ------------------------------------------------------------------
    # PHASE-02B-02: Durable Crawl Frontier & Continuation Run Persistence
    # ------------------------------------------------------------------

    def upsert_frontier_entries(
        self,
        entries: List[Any],
        *,
        allow_state_overwrite: bool = False,
    ) -> int:
        """
        Atomically persist or update durable crawl frontier entries.
        When allow_state_overwrite=False (e.g. discovering new links), existing
        entries are NEVER downgraded or overwritten (preventing duplicate URLs or
        re-queueing already retrieved/terminal URLs).
        """
        if not entries:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        affected = 0
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            for e in entries:
                entry_id = e.ensure_entry_id()
                c_at = e.created_at or now_iso
                u_at = e.updated_at or now_iso
                ctx_json = json.dumps(e.frozen_context_json, ensure_ascii=False) if e.frozen_context_json is not None else None
                if allow_state_overwrite:
                    conn.execute(
                        """
                        INSERT INTO crawl_frontier_entries (
                            frontier_entry_id, candidate_id, authorized_domain, normalized_url,
                            original_url, discovery_source, parent_url, depth, page_type,
                            priority_score, frontier_state, retrieval_status, extraction_quality_status,
                            http_status, attempt_count, last_attempt_at, last_error_class,
                            last_error_message, retry_eligible, next_eligible_retry_at,
                            source_snapshot_id, last_snapshot_id, frozen_context_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(candidate_id, authorized_domain, normalized_url) DO UPDATE SET
                            page_type = excluded.page_type,
                            priority_score = excluded.priority_score,
                            frontier_state = excluded.frontier_state,
                            retrieval_status = excluded.retrieval_status,
                            extraction_quality_status = excluded.extraction_quality_status,
                            http_status = excluded.http_status,
                            attempt_count = excluded.attempt_count,
                            last_attempt_at = excluded.last_attempt_at,
                            last_error_class = excluded.last_error_class,
                            last_error_message = excluded.last_error_message,
                            retry_eligible = excluded.retry_eligible,
                            next_eligible_retry_at = excluded.next_eligible_retry_at,
                            last_snapshot_id = COALESCE(excluded.last_snapshot_id, crawl_frontier_entries.last_snapshot_id),
                            frozen_context_json = COALESCE(excluded.frozen_context_json, crawl_frontier_entries.frozen_context_json),
                            updated_at = excluded.updated_at;
                        """,
                        (
                            entry_id, e.candidate_id, e.authorized_domain, e.normalized_url,
                            e.original_url, e.discovery_source, e.parent_url, int(e.depth), e.page_type,
                            int(e.priority_score), e.frontier_state, e.retrieval_status, e.extraction_quality_status,
                            e.http_status, int(e.attempt_count), e.last_attempt_at, e.last_error_class,
                            e.last_error_message, 1 if e.retry_eligible else 0, e.next_eligible_retry_at,
                            e.source_snapshot_id, e.last_snapshot_id, ctx_json, c_at, u_at,
                        ),
                    )
                    affected += 1
                else:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO crawl_frontier_entries (
                            frontier_entry_id, candidate_id, authorized_domain, normalized_url,
                            original_url, discovery_source, parent_url, depth, page_type,
                            priority_score, frontier_state, retrieval_status, extraction_quality_status,
                            http_status, attempt_count, last_attempt_at, last_error_class,
                            last_error_message, retry_eligible, next_eligible_retry_at,
                            source_snapshot_id, last_snapshot_id, frozen_context_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            entry_id, e.candidate_id, e.authorized_domain, e.normalized_url,
                            e.original_url, e.discovery_source, e.parent_url, int(e.depth), e.page_type,
                            int(e.priority_score), e.frontier_state, e.retrieval_status, e.extraction_quality_status,
                            e.http_status, int(e.attempt_count), e.last_attempt_at, e.last_error_class,
                            e.last_error_message, 1 if e.retry_eligible else 0, e.next_eligible_retry_at,
                            e.source_snapshot_id, e.last_snapshot_id, ctx_json, c_at, u_at,
                        ),
                    )
                    affected += cur.rowcount
            conn.commit()
        return affected

    def list_frontier_entries(
        self,
        candidate_id: str,
        authorized_domain: str,
    ) -> List[Any]:
        """Load all durable crawl frontier entries for a candidate/domain."""
        from sales_engine.research.crawl_frontier import CrawlFrontierEntry

        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM crawl_frontier_entries
                WHERE candidate_id = ? AND authorized_domain = ?
                ORDER BY priority_score DESC, depth ASC, normalized_url ASC;
                """,
                (candidate_id, authorized_domain),
            ).fetchall()
        out = []
        for r in rows:
            ctx = None
            if r["frozen_context_json"]:
                try:
                    ctx = json.loads(r["frozen_context_json"])
                except Exception:
                    ctx = None
            out.append(
                CrawlFrontierEntry(
                    frontier_entry_id=r["frontier_entry_id"],
                    candidate_id=r["candidate_id"],
                    authorized_domain=r["authorized_domain"],
                    normalized_url=r["normalized_url"],
                    original_url=r["original_url"],
                    discovery_source=r["discovery_source"],
                    parent_url=r["parent_url"],
                    depth=int(r["depth"]),
                    page_type=r["page_type"],
                    priority_score=int(r["priority_score"]),
                    frontier_state=r["frontier_state"],
                    retrieval_status=r["retrieval_status"],
                    extraction_quality_status=r["extraction_quality_status"],
                    http_status=r["http_status"],
                    attempt_count=int(r["attempt_count"]),
                    last_attempt_at=r["last_attempt_at"],
                    last_error_class=r["last_error_class"],
                    last_error_message=r["last_error_message"],
                    retry_eligible=bool(r["retry_eligible"]),
                    next_eligible_retry_at=r["next_eligible_retry_at"],
                    source_snapshot_id=r["source_snapshot_id"],
                    last_snapshot_id=r["last_snapshot_id"],
                    frozen_context_json=ctx,
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
            )
        return out

    def get_frontier_summary(
        self,
        candidate_id: str,
        authorized_domain: str,
    ) -> Dict[str, Any]:
        """Read-only summary of durable frontier state and latest continuation run."""
        with self._get_connection() as conn:
            tbl_exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='crawl_frontier_entries';"
            ).fetchone()
            if not tbl_exists:
                return {"has_frontier": False}

            rows = conn.execute(
                """
                SELECT frontier_state, retry_eligible, COUNT(*) AS cnt
                FROM crawl_frontier_entries
                WHERE candidate_id = ? AND authorized_domain = ?
                GROUP BY frontier_state, retry_eligible;
                """,
                (candidate_id, authorized_domain),
            ).fetchall()

            run_row = conn.execute(
                """
                SELECT * FROM crawl_continuation_runs
                WHERE candidate_id = ? AND authorized_domain = ?
                ORDER BY started_at DESC
                LIMIT 1;
                """,
                (candidate_id, authorized_domain),
            ).fetchone()

        pending = 0
        retrieved = 0
        retry_eligible_failures = 0
        transient_exhausted = 0
        terminal_failures = 0
        security_blocked = 0
        incomplete_extraction = 0
        total = 0
        for r in rows:
            st = r["frontier_state"]
            cnt = int(r["cnt"])
            total += cnt
            if st == "PENDING":
                pending += cnt
            elif st == "RETRIEVED":
                retrieved += cnt
            elif st == "TRANSIENT_FAILURE":
                if r["retry_eligible"]:
                    retry_eligible_failures += cnt
                else:
                    transient_exhausted += cnt
            elif st == "TERMINAL_FAILURE":
                terminal_failures += cnt
            elif st == "SECURITY_BLOCKED":
                security_blocked += cnt
            elif st == "INCOMPLETE_EXTRACTION":
                incomplete_extraction += cnt

        remaining_actionable = pending + retry_eligible_failures
        latest_run = dict(run_row) if run_row else None
        return {
            "has_frontier": total > 0 or latest_run is not None,
            "total_discovered": total,
            "pending_count": pending,
            "retrieved_usable_count": retrieved,
            "retry_eligible_failures_count": retry_eligible_failures,
            "transient_exhausted_count": transient_exhausted,
            "terminal_failures_count": terminal_failures + transient_exhausted,
            "security_blocked_count": security_blocked,
            "incomplete_extraction_count": incomplete_extraction,
            "remaining_frontier_count": remaining_actionable,
            "frontier_exhausted": (total > 0 and remaining_actionable == 0),
            "latest_run": latest_run,
        }

    def start_crawl_run(
        self,
        *,
        candidate_id: str,
        authorized_domain: str,
        parent_snapshot_id: Optional[str],
        requested_max_pages: int,
        previous_pages_count: int = 0,
    ) -> str:
        run_id = f"crun_{uuid.uuid4().hex[:14]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO crawl_continuation_runs (
                    run_id, candidate_id, authorized_domain, parent_snapshot_id,
                    status, requested_max_pages, previous_pages_count,
                    started_at, updated_at
                ) VALUES (?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?);
                """,
                (
                    run_id, candidate_id, authorized_domain, parent_snapshot_id,
                    int(requested_max_pages), int(previous_pages_count), now_iso, now_iso,
                ),
            )
            conn.commit()
        return run_id

    def finish_crawl_run(
        self,
        run_id: str,
        *,
        status: str,
        result_snapshot_id: Optional[str] = None,
        previous_pages_count: int = 0,
        newly_retrieved_count: int = 0,
        usable_content_count: int = 0,
        remaining_frontier_count: int = 0,
        retry_eligible_failures_count: int = 0,
        terminal_failures_count: int = 0,
        incomplete_extraction_count: int = 0,
        diagnostic_summary: Optional[str] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE crawl_continuation_runs
                SET status = ?,
                    result_snapshot_id = ?,
                    previous_pages_count = ?,
                    newly_retrieved_count = ?,
                    usable_content_count = ?,
                    remaining_frontier_count = ?,
                    retry_eligible_failures_count = ?,
                    terminal_failures_count = ?,
                    incomplete_extraction_count = ?,
                    diagnostic_summary = ?,
                    updated_at = ?,
                    completed_at = ?
                WHERE run_id = ?;
                """,
                (
                    status, result_snapshot_id, int(previous_pages_count),
                    int(newly_retrieved_count), int(usable_content_count),
                    int(remaining_frontier_count), int(retry_eligible_failures_count),
                    int(terminal_failures_count), int(incomplete_extraction_count),
                    diagnostic_summary, now_iso, now_iso, run_id,
                ),
            )
            conn.commit()

    def reclaim_interrupted_crawl_runs(
        self,
        candidate_id: str,
        *,
        stale_after_seconds: float = 600.0,
        now_ts: Optional[float] = None,
    ) -> int:
        """Mark stale RUNNING continuation runs as INTERRUPTED so restarts recover cleanly."""
        import time as _time
        cur_ts = now_ts if now_ts is not None else _time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        reclaimed = 0
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                "SELECT run_id, updated_at FROM crawl_continuation_runs WHERE candidate_id = ? AND status = 'RUNNING';",
                (candidate_id,),
            ).fetchall()
            for r in rows:
                try:
                    dt = datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age = cur_ts - dt.timestamp()
                except Exception:
                    age = stale_after_seconds + 1.0
                if age >= stale_after_seconds:
                    conn.execute(
                        """
                        UPDATE crawl_continuation_runs
                        SET status = 'INTERRUPTED',
                            diagnostic_summary = COALESCE(diagnostic_summary, 'Interrupted run reclaimed after restart/timeout.'),
                            updated_at = ?,
                            completed_at = ?
                        WHERE run_id = ?;
                        """,
                        (now_iso, now_iso, r["run_id"]),
                    )
                    reclaimed += 1
            conn.commit()
        return reclaimed

    # ------------------------------------------------------------------
    # PHASE-02C-02 / STAB-05B-R: Versioned Operator Page Selection Persistence
    # ------------------------------------------------------------------

    def _ensure_page_selection_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotent additive migration for stable selection revision & continuation review metadata."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(research_page_selections);").fetchall()}
        add_cols = (
            ("selection_revision", "INTEGER DEFAULT 1"),
            ("selected_page_identities_json", "TEXT"),
            ("needs_review", "INTEGER DEFAULT 0"),
            ("review_reasons_json", "TEXT"),
            ("remapped_from_snapshot_id", "TEXT"),
        )
        for cname, ctype in add_cols:
            if cname not in cols:
                conn.execute(f"ALTER TABLE research_page_selections ADD COLUMN {cname} {ctype};")

    def save_page_selection(
        self,
        *,
        candidate_id: str,
        snapshot_id: str,
        snapshot_checksum: str,
        selection_mode: str,
        selected_evidence_ids: List[str],
        excluded_evidence_ids: List[str],
        content_fingerprints: Dict[str, str],
        selection_policy_version: str,
        selection_plan_fingerprint: str,
        knowledge_provenance: Optional[Dict[str, Any]],
        operator_id: str,
        selected_page_identities: Optional[List[Dict[str, Any]]] = None,
        needs_review: bool = False,
        review_reasons: Optional[List[str]] = None,
        remapped_from_snapshot_id: Optional[str] = None,
    ) -> str:
        """Atomically persist a versioned operator page selection (never mutates on GET)."""
        selection_id = f"psel_{uuid.uuid4().hex[:14]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            self._ensure_page_selection_columns(conn)
            rev_row = conn.execute(
                """
                SELECT COALESCE(MAX(selection_revision), 0) AS max_rev
                FROM research_page_selections
                WHERE candidate_id = ? AND snapshot_id = ?;
                """,
                (candidate_id, snapshot_id),
            ).fetchone()
            next_rev = int((rev_row["max_rev"] if rev_row else 0) or 0) + 1
            conn.execute(
                """
                UPDATE research_page_selections
                SET is_active = 0
                WHERE candidate_id = ? AND snapshot_id = ? AND is_active = 1;
                """,
                (candidate_id, snapshot_id),
            )
            conn.execute(
                """
                INSERT INTO research_page_selections (
                    selection_id, candidate_id, snapshot_id, snapshot_checksum,
                    selection_mode, selected_evidence_ids_json, excluded_evidence_ids_json,
                    content_fingerprints_json, selection_policy_version,
                    selection_plan_fingerprint, knowledge_provenance_json,
                    operator_id, is_active, created_at,
                    selection_revision, selected_page_identities_json,
                    needs_review, review_reasons_json, remapped_from_snapshot_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?);
                """,
                (
                    selection_id,
                    candidate_id,
                    snapshot_id,
                    snapshot_checksum,
                    selection_mode,
                    json.dumps(list(selected_evidence_ids), ensure_ascii=False),
                    json.dumps(list(excluded_evidence_ids), ensure_ascii=False),
                    json.dumps(dict(content_fingerprints), ensure_ascii=False),
                    selection_policy_version,
                    selection_plan_fingerprint,
                    json.dumps(knowledge_provenance, ensure_ascii=False) if knowledge_provenance is not None else None,
                    operator_id,
                    now_iso,
                    next_rev,
                    json.dumps(list(selected_page_identities or []), ensure_ascii=False),
                    1 if needs_review else 0,
                    json.dumps(list(review_reasons or []), ensure_ascii=False),
                    remapped_from_snapshot_id,
                ),
            )
            conn.commit()
        return selection_id

    def get_active_page_selection(
        self,
        candidate_id: str,
        snapshot_id: str,
        *,
        expected_snapshot_checksum: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read-only lookup of the active saved operator selection for (candidate_id, snapshot_id)."""
        if not self.db_path.exists():
            return None
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='research_page_selections';"
            ).fetchone()
            if not tbl:
                return None
            row = conn.execute(
                """
                SELECT * FROM research_page_selections
                WHERE candidate_id = ? AND snapshot_id = ? AND is_active = 1
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1;
                """,
                (candidate_id, snapshot_id),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["selected_evidence_ids"] = json.loads(d.get("selected_evidence_ids_json") or "[]")
        d["excluded_evidence_ids"] = json.loads(d.get("excluded_evidence_ids_json") or "[]")
        d["content_fingerprints"] = json.loads(d.get("content_fingerprints_json") or "{}")
        d["knowledge_provenance"] = json.loads(d["knowledge_provenance_json"]) if d.get("knowledge_provenance_json") else None
        d["selection_revision"] = int(d.get("selection_revision") or 1)
        d["selected_page_identities"] = json.loads(d.get("selected_page_identities_json") or "[]") if d.get("selected_page_identities_json") else []
        d["needs_review"] = bool(d.get("needs_review"))
        d["review_reasons"] = json.loads(d.get("review_reasons_json") or "[]") if d.get("review_reasons_json") else []
        d["remapped_from_snapshot_id"] = d.get("remapped_from_snapshot_id")
        is_stale = bool(expected_snapshot_checksum and d.get("snapshot_checksum") != expected_snapshot_checksum)
        d["is_stale"] = is_stale
        return d

    def remap_page_selection_for_continuation(
        self,
        *,
        candidate_id: str,
        old_snapshot: ResearchSnapshot,
        new_snapshot: ResearchSnapshot,
    ) -> Optional[Dict[str, Any]]:
        """
        Preserve an operator's saved MANUAL_OVERRIDE selection across a cumulative
        Continue Crawl snapshot transition using stable evidence identity (normalized URL
        + content hash), rather than temporary EV_01 list positions.

        - Preserves all valid selected pages present in `new_snapshot`.
        - Never silently replaces manual selection with automatic recommendations.
        - Flags `needs_review=True` if any previously selected evidence was removed
          or its content hash materially changed in `new_snapshot`.
        """
        from sales_engine.research.intelligent_page_selector import (
            SelectionOverrideContract,
            run_intelligent_page_selection,
        )

        old_sel = self.get_active_page_selection(
            candidate_id,
            old_snapshot.snapshot_id,
            expected_snapshot_checksum=old_snapshot.content_checksum,
        )
        if not old_sel or old_sel.get("selection_mode") != "MANUAL_OVERRIDE":
            return None

        def _norm_url_key(u: Optional[str]) -> str:
            raw = (u or "").strip().lower()
            if not raw:
                return ""
            if raw.endswith("/") and raw.count("/") > 2:
                raw = raw.rstrip("/")
            return raw

        old_pages_by_ev = {p.evidence_id: p for p in (old_snapshot.pages or [])}
        old_identities_by_ev: Dict[str, Dict[str, Any]] = {}
        for ident in (old_sel.get("selected_page_identities") or []):
            if isinstance(ident, dict) and ident.get("evidence_id"):
                old_identities_by_ev[str(ident["evidence_id"])] = ident

        new_by_url_hash: Dict[Tuple[str, str], PageEvidence] = {}
        new_by_url: Dict[str, PageEvidence] = {}
        new_by_hash: Dict[str, PageEvidence] = {}
        for np in (new_snapshot.pages or []):
            n_url = _norm_url_key(np.resolved_url or np.requested_url)
            n_hash = (np.body_content_sha256 or np.content_sha256 or "").strip()
            if n_url and n_hash:
                new_by_url_hash.setdefault((n_url, n_hash), np)
            if n_url:
                new_by_url.setdefault(n_url, np)
            if n_hash:
                new_by_hash.setdefault(n_hash, np)

        remapped_ids: List[str] = []
        remapped_identities: List[Dict[str, Any]] = []
        review_reasons: List[str] = []
        old_fps = old_sel.get("content_fingerprints") or {}

        for old_ev_id in (old_sel.get("selected_evidence_ids") or []):
            ident = old_identities_by_ev.get(old_ev_id) or {}
            old_p = old_pages_by_ev.get(old_ev_id)
            orig_url = _norm_url_key(
                ident.get("resolved_url")
                or ident.get("normalized_url")
                or (old_p.resolved_url if old_p else None)
                or (old_p.requested_url if old_p else None)
            )
            orig_hash = (
                ident.get("body_content_sha256")
                or ident.get("content_sha256")
                or old_fps.get(old_ev_id)
                or (old_p.body_content_sha256 if old_p else None)
                or (old_p.content_sha256 if old_p else None)
                or ""
            ).strip()

            matched: Optional[PageEvidence] = None
            if orig_url and orig_hash and (orig_url, orig_hash) in new_by_url_hash:
                matched = new_by_url_hash[(orig_url, orig_hash)]
            elif orig_url and orig_url in new_by_url:
                matched = new_by_url[orig_url]
                new_h = (matched.body_content_sha256 or matched.content_sha256 or "").strip()
                if orig_hash and new_h and new_h != orig_hash:
                    review_reasons.append(
                        f"Selected page '{matched.resolved_url}' content changed during continuation (review required)."
                    )
            elif orig_hash and orig_hash in new_by_hash:
                matched = new_by_hash[orig_hash]
                review_reasons.append(
                    f"Selected evidence '{old_ev_id}' matched by content hash at new URL '{matched.resolved_url}' (review required)."
                )
            else:
                review_reasons.append(
                    f"Previously selected page '{orig_url or old_ev_id}' is no longer present in cumulative snapshot '{new_snapshot.snapshot_id}'."
                )

            if matched is not None and matched.evidence_id not in remapped_ids:
                remapped_ids.append(matched.evidence_id)
                remapped_identities.append({
                    "evidence_id": matched.evidence_id,
                    "normalized_url": _norm_url_key(matched.resolved_url or matched.requested_url),
                    "resolved_url": matched.resolved_url or matched.requested_url,
                    "content_sha256": matched.content_sha256,
                    "body_content_sha256": matched.body_content_sha256 or matched.content_sha256,
                    "title": matched.title or "",
                })

        ov = SelectionOverrideContract(
            selected_evidence_ids=remapped_ids,
            selection_mode="MANUAL_OVERRIDE",
            override_actor=old_sel.get("operator_id") or "operator",
        )
        _, _, meta = run_intelligent_page_selection(new_snapshot, overrides=ov)
        excluded_ids = [p.evidence_id for p in (new_snapshot.pages or []) if p.evidence_id not in set(remapped_ids)]
        needs_rev = bool(review_reasons) or bool(old_sel.get("needs_review"))
        sel_id = self.save_page_selection(
            candidate_id=candidate_id,
            snapshot_id=new_snapshot.snapshot_id,
            snapshot_checksum=new_snapshot.content_checksum,
            selection_mode="MANUAL_OVERRIDE",
            selected_evidence_ids=remapped_ids,
            excluded_evidence_ids=excluded_ids,
            content_fingerprints=meta.get("content_fingerprints") or {},
            selection_policy_version=meta.get("selection_policy_version") or "2.3.0",
            selection_plan_fingerprint=meta.get("selection_plan_fingerprint") or "",
            knowledge_provenance=meta.get("knowledge_provenance"),
            operator_id=old_sel.get("operator_id") or "operator",
            selected_page_identities=remapped_identities,
            needs_review=needs_rev,
            review_reasons=review_reasons,
            remapped_from_snapshot_id=old_snapshot.snapshot_id,
        )
        return {
            "selection_id": sel_id,
            "selected_evidence_ids": remapped_ids,
            "needs_review": needs_rev,
            "review_reasons": review_reasons,
            "remapped_from_snapshot_id": old_snapshot.snapshot_id,
        }

    def list_page_selections(self, candidate_id: str, snapshot_id: str) -> List[Dict[str, Any]]:
        """Return historical saved selections for reversibility & audit."""
        with self._get_connection() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='research_page_selections';"
            ).fetchone()
            if not tbl:
                return []
            rows = conn.execute(
                """
                SELECT * FROM research_page_selections
                WHERE candidate_id = ? AND snapshot_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id, snapshot_id),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["selected_evidence_ids"] = json.loads(d.get("selected_evidence_ids_json") or "[]")
            d["excluded_evidence_ids"] = json.loads(d.get("excluded_evidence_ids_json") or "[]")
            out.append(d)
        return out
