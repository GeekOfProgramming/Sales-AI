from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sales_engine.knowledge.diff import diff_knowledge_snapshots
from sales_engine.knowledge.models import (
    ALLOWED_COMMERCIAL_STATUSES,
    ApprovalRevisionRecord,
    CommercialStatus,
    DEFAULT_KNOWLEDGE_ID,
    PybimKnowledgeSnapshot,
    ServiceApprovalRecord,
    VersionActivationEvent,
)

EXPECTED_CATALOG_SCHEMA = "pybim.service-catalog/2.5"


class PybimKnowledgeStore:
    """
    Additive, idempotent SQLite persistence for immutable pyBIM Knowledge snapshots,
    commercial approval revisions, and atomic version activation history.
    """

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._ensure_schema()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _ensure_schema(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    knowledge_id TEXT NOT NULL DEFAULT 'pybim_central_knowledge',
                    version_number INTEGER NOT NULL DEFAULT 1,
                    parent_snapshot_id TEXT,
                    approval_revision INTEGER NOT NULL DEFAULT 1,
                    lifecycle_state TEXT NOT NULL DEFAULT 'proposed',
                    snapshot_checksum TEXT UNIQUE NOT NULL,
                    source_schema TEXT NOT NULL,
                    source_repo TEXT,
                    source_ref TEXT,
                    source_date TEXT,
                    last_rechecked_date TEXT,
                    created_by TEXT NOT NULL DEFAULT 'system',
                    imported_at TEXT NOT NULL,
                    activated_at TEXT,
                    activated_by TEXT,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                """
            )
            # Additive migration for pre-02K-02 tables
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(pybim_knowledge_snapshots);").fetchall()
            }
            additive_cols = [
                ("knowledge_id", "TEXT NOT NULL DEFAULT 'pybim_central_knowledge'"),
                ("version_number", "INTEGER NOT NULL DEFAULT 1"),
                ("parent_snapshot_id", "TEXT"),
                ("approval_revision", "INTEGER NOT NULL DEFAULT 1"),
                ("lifecycle_state", "TEXT NOT NULL DEFAULT 'proposed'"),
                ("created_by", "TEXT NOT NULL DEFAULT 'system'"),
                ("activated_at", "TEXT"),
                ("activated_by", "TEXT"),
            ]
            for col_name, col_def in additive_cols:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE pybim_knowledge_snapshots ADD COLUMN {col_name} {col_def};")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_service_families (
                    snapshot_id TEXT NOT NULL,
                    family_number INTEGER NOT NULL,
                    names_json TEXT NOT NULL,
                    summary_fa TEXT NOT NULL,
                    PRIMARY KEY (snapshot_id, family_number),
                    FOREIGN KEY (snapshot_id) REFERENCES pybim_knowledge_snapshots(snapshot_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_services (
                    snapshot_id TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    family_number INTEGER NOT NULL,
                    names_json TEXT NOT NULL,
                    description_fa TEXT NOT NULL,
                    audiences_json TEXT NOT NULL,
                    deliverable_example_fa TEXT NOT NULL,
                    commercial_status TEXT NOT NULL,
                    review_required INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (snapshot_id, service_id),
                    FOREIGN KEY (snapshot_id) REFERENCES pybim_knowledge_snapshots(snapshot_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_cross_cutting_packages (
                    snapshot_id TEXT NOT NULL,
                    package_id TEXT NOT NULL,
                    names_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    description_fa TEXT NOT NULL,
                    audiences_json TEXT NOT NULL,
                    deliverables_json TEXT NOT NULL,
                    PRIMARY KEY (snapshot_id, package_id),
                    FOREIGN KEY (snapshot_id) REFERENCES pybim_knowledge_snapshots(snapshot_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_approval_revisions (
                    knowledge_id TEXT NOT NULL,
                    approval_revision INTEGER NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    parent_revision INTEGER,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (knowledge_id, approval_revision),
                    FOREIGN KEY (snapshot_id) REFERENCES pybim_knowledge_snapshots(snapshot_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_service_approvals (
                    knowledge_id TEXT NOT NULL,
                    approval_revision INTEGER NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    source_status TEXT NOT NULL,
                    approved_status TEXT NOT NULL,
                    approval_decision TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    decided_at TEXT NOT NULL,
                    PRIMARY KEY (knowledge_id, approval_revision, service_id),
                    FOREIGN KEY (knowledge_id, approval_revision)
                        REFERENCES pybim_knowledge_approval_revisions(knowledge_id, approval_revision) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pybim_knowledge_activation_history (
                    activation_id TEXT PRIMARY KEY,
                    knowledge_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    version_number INTEGER NOT NULL,
                    approval_revision INTEGER NOT NULL,
                    previous_snapshot_id TEXT,
                    previous_approval_revision INTEGER,
                    activated_by TEXT NOT NULL,
                    activated_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (snapshot_id) REFERENCES pybim_knowledge_snapshots(snapshot_id) ON DELETE CASCADE
                );
                """
            )

    def _hydrate_snapshot_row(self, row: sqlite3.Row) -> PybimKnowledgeSnapshot:
        snap = PybimKnowledgeSnapshot.model_validate_json(row["payload_json"])
        keys = row.keys()
        if "version_number" in keys and row["version_number"] is not None:
            snap.version_number = int(row["version_number"])
        if "approval_revision" in keys and row["approval_revision"] is not None:
            snap.approval_revision = int(row["approval_revision"])
        if "lifecycle_state" in keys and row["lifecycle_state"]:
            snap.lifecycle_state = row["lifecycle_state"]
        if "parent_snapshot_id" in keys:
            snap.parent_snapshot_id = row["parent_snapshot_id"]
        if "activated_at" in keys:
            snap.activated_at = row["activated_at"]
        if "activated_by" in keys:
            snap.activated_by = row["activated_by"]
        return snap

    def save_snapshot(
        self,
        snapshot: PybimKnowledgeSnapshot,
        *,
        activate_if_first: bool = False,
    ) -> PybimKnowledgeSnapshot:
        """
        Idempotently persist a validated immutable knowledge snapshot.
        If an identical snapshot_checksum already exists, return the existing snapshot
        without creating a duplicate version or overwriting approved data.
        """
        with self._lock, self._get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_checksum = ? LIMIT 1;",
                (snapshot.snapshot_checksum,),
            ).fetchone()
            if existing:
                return self._hydrate_snapshot_row(existing)

            max_ver_row = conn.execute(
                "SELECT COALESCE(MAX(version_number), 0) AS max_v FROM pybim_knowledge_snapshots WHERE knowledge_id = ?;",
                (snapshot.knowledge_id,),
            ).fetchone()
            next_ver = int(max_ver_row["max_v"] or 0) + 1
            snapshot.version_number = next_ver

            has_active = conn.execute(
                "SELECT 1 FROM pybim_knowledge_snapshots WHERE knowledge_id = ? AND is_active = 1 LIMIT 1;",
                (snapshot.knowledge_id,),
            ).fetchone()
            is_active = 1 if (activate_if_first and not has_active) else 0
            if is_active:
                snapshot.lifecycle_state = "active"
                snapshot.activated_at = snapshot.activated_at or snapshot.created_at
                snapshot.activated_by = snapshot.activated_by or snapshot.created_by
            elif snapshot.lifecycle_state == "active":
                snapshot.lifecycle_state = "proposed"

            payload_json = snapshot.model_dump_json()

            conn.execute(
                """
                INSERT INTO pybim_knowledge_snapshots (
                    snapshot_id, knowledge_id, version_number, parent_snapshot_id,
                    approval_revision, lifecycle_state, snapshot_checksum,
                    source_schema, source_repo, source_ref, source_date,
                    last_rechecked_date, created_by, imported_at,
                    activated_at, activated_by, is_active, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    snapshot.snapshot_id,
                    snapshot.knowledge_id,
                    snapshot.version_number,
                    snapshot.parent_snapshot_id,
                    snapshot.approval_revision,
                    snapshot.lifecycle_state,
                    snapshot.snapshot_checksum,
                    snapshot.provenance.source_schema,
                    snapshot.provenance.source_repo,
                    snapshot.provenance.source_ref,
                    snapshot.provenance.source_date,
                    snapshot.provenance.last_rechecked_date,
                    snapshot.created_by,
                    snapshot.provenance.imported_at,
                    snapshot.activated_at,
                    snapshot.activated_by,
                    is_active,
                    payload_json,
                ),
            )

            for fam in snapshot.families:
                conn.execute(
                    """
                    INSERT INTO pybim_service_families (
                        snapshot_id, family_number, names_json, summary_fa
                    ) VALUES (?, ?, ?, ?);
                    """,
                    (
                        snapshot.snapshot_id,
                        fam.family_number,
                        json.dumps(fam.names, ensure_ascii=False),
                        fam.summary_fa,
                    ),
                )

            for svc in snapshot.services:
                conn.execute(
                    """
                    INSERT INTO pybim_services (
                        snapshot_id, service_id, family_number, names_json,
                        description_fa, audiences_json, deliverable_example_fa,
                        commercial_status, review_required
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        snapshot.snapshot_id,
                        svc.service_id,
                        svc.family_number,
                        json.dumps(svc.names, ensure_ascii=False),
                        svc.description_fa,
                        json.dumps(svc.audiences, ensure_ascii=False),
                        svc.deliverable_example_fa,
                        svc.commercial_status,
                        1 if svc.review_required else 0,
                    ),
                )

            for pkg in snapshot.cross_cutting_packages:
                conn.execute(
                    """
                    INSERT INTO pybim_cross_cutting_packages (
                        snapshot_id, package_id, names_json, status,
                        description_fa, audiences_json, deliverables_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        snapshot.snapshot_id,
                        pkg.package_id,
                        json.dumps(pkg.names, ensure_ascii=False),
                        pkg.status,
                        pkg.description_fa,
                        json.dumps(pkg.audiences, ensure_ascii=False),
                        json.dumps(pkg.deliverables_fa, ensure_ascii=False),
                    ),
                )

        return snapshot

    def record_approval_revision(
        self,
        snapshot_id: str,
        *,
        actor: str,
        reason: str = "",
        overrides: Optional[Dict[str, Tuple[CommercialStatus, str]]] = None,
        base_revision: Optional[int] = None,
    ) -> ApprovalRevisionRecord:
        """
        Create an immutable commercial approval revision for a snapshot.
        Approval changes are versioned even when source bytes are unchanged.
        Enforces commercial safety:
          - Unchanged services retain prior approved status from base_revision.
          - Added or materially modified services require human review unless explicitly overridden.
          - Removed services are marked 'withdrawn' and excluded from active offers.
          - Conditional services remain conditional unless explicitly overridden.
          - Never auto-promotes source commercial status.
        """
        if not actor or not actor.strip():
            raise ValueError("Approval actor is required.")
        now_iso = datetime.now(timezone.utc).isoformat()
        overrides = overrides or {}

        with self._lock, self._get_connection() as conn:
            snap_row = conn.execute(
                "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_id = ? LIMIT 1;",
                (snapshot_id,),
            ).fetchone()
            if not snap_row:
                raise ValueError(f"Snapshot '{snapshot_id}' not found.")
            target_snap = self._hydrate_snapshot_row(snap_row)
            kid = target_snap.knowledge_id

            max_rev_row = conn.execute(
                "SELECT COALESCE(MAX(approval_revision), 0) AS max_r FROM pybim_knowledge_approval_revisions WHERE knowledge_id = ?;",
                (kid,),
            ).fetchone()
            new_rev = int(max_rev_row["max_r"] or 0) + 1

            base_rev_obj: Optional[ApprovalRevisionRecord] = None
            base_snap: Optional[PybimKnowledgeSnapshot] = None
            if base_revision is not None:
                b_row = conn.execute(
                    "SELECT payload_json FROM pybim_knowledge_approval_revisions WHERE knowledge_id = ? AND approval_revision = ? LIMIT 1;",
                    (kid, base_revision),
                ).fetchone()
                if not b_row:
                    raise ValueError(f"Base approval revision {base_revision} not found for '{kid}'.")
                base_rev_obj = ApprovalRevisionRecord.model_validate_json(b_row["payload_json"])
                bs_row = conn.execute(
                    "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_id = ? LIMIT 1;",
                    (base_rev_obj.snapshot_id,),
                ).fetchone()
                if bs_row:
                    base_snap = self._hydrate_snapshot_row(bs_row)

            diff_by_id: Dict[str, Tuple[str, bool]] = {}
            removed_ids: List[str] = []
            if base_snap is not None:
                diff = diff_knowledge_snapshots(base_snap, target_snap)
                for d in diff.service_diffs:
                    if d.change_type == "removed":
                        removed_ids.append(d.item_id)
                    else:
                        diff_by_id[d.item_id] = (d.change_type, d.material_change)

            service_approvals: Dict[str, ServiceApprovalRecord] = {}
            for svc in target_snap.services:
                sid = svc.service_id
                src_st = svc.commercial_status
                if sid in overrides:
                    ov_status, ov_reason = overrides[sid]
                    if ov_status not in ALLOWED_COMMERCIAL_STATUSES:
                        raise ValueError(f"Invalid commercial status '{ov_status}' for '{sid}'.")
                    app_status = ov_status
                    decision = (
                        "conditional"
                        if app_status == "user_confirmed_conditional"
                        else ("review_required" if app_status == "needs_human_review" else "approved")
                    )
                    dec_reason = ov_reason or reason
                elif base_rev_obj is not None and sid in base_rev_obj.service_approvals:
                    ch_type, is_mat = diff_by_id.get(sid, ("unchanged", False))
                    prev_app = base_rev_obj.service_approvals[sid]
                    if ch_type == "unchanged" or (ch_type == "modified" and not is_mat):
                        app_status = prev_app.approved_status
                        decision = prev_app.approval_decision
                        dec_reason = prev_app.reason or "Preserved unchanged approval from prior revision"
                    else:
                        app_status = "needs_human_review"
                        decision = "review_required"
                        dec_reason = f"Material change ({ch_type}) requires renewed commercial review"
                elif base_rev_obj is not None:
                    # Newly added service in updated snapshot -> requires human review
                    app_status = "needs_human_review"
                    decision = "review_required"
                    dec_reason = "New service requires human commercial review"
                else:
                    # Initial baseline approval overlay preserves source labels without auto-promoting
                    app_status = src_st
                    if src_st == "user_confirmed_conditional":
                        decision = "conditional"
                    elif src_st == "needs_human_review":
                        decision = "review_required"
                    else:
                        decision = "approved"
                    dec_reason = reason or "Initial source baseline imported without status promotion"

                service_approvals[sid] = ServiceApprovalRecord(
                    knowledge_id=kid,
                    approval_revision=new_rev,
                    snapshot_id=snapshot_id,
                    service_id=sid,
                    source_status=src_st,
                    approved_status=app_status,
                    approval_decision=decision,
                    actor=actor.strip(),
                    reason=dec_reason,
                    decided_at=now_iso,
                )

            # Removed services from base_rev_obj are explicitly marked withdrawn
            for rem_sid in removed_ids:
                prev_app = base_rev_obj.service_approvals.get(rem_sid) if base_rev_obj else None
                service_approvals[rem_sid] = ServiceApprovalRecord(
                    knowledge_id=kid,
                    approval_revision=new_rev,
                    snapshot_id=snapshot_id,
                    service_id=rem_sid,
                    source_status=prev_app.source_status if prev_app else "needs_human_review",
                    approved_status="needs_human_review",
                    approval_decision="withdrawn",
                    actor=actor.strip(),
                    reason="Removed from target knowledge snapshot",
                    decided_at=now_iso,
                )

            rev_record = ApprovalRevisionRecord(
                knowledge_id=kid,
                approval_revision=new_rev,
                snapshot_id=snapshot_id,
                parent_revision=base_revision,
                actor=actor.strip(),
                reason=reason,
                created_at=now_iso,
                service_approvals=service_approvals,
            )

            conn.execute(
                """
                INSERT INTO pybim_knowledge_approval_revisions (
                    knowledge_id, approval_revision, snapshot_id, parent_revision,
                    actor, reason, created_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    kid,
                    new_rev,
                    snapshot_id,
                    base_revision,
                    actor.strip(),
                    reason,
                    now_iso,
                    rev_record.model_dump_json(),
                ),
            )
            for sa in service_approvals.values():
                conn.execute(
                    """
                    INSERT INTO pybim_knowledge_service_approvals (
                        knowledge_id, approval_revision, snapshot_id, service_id,
                        source_status, approved_status, approval_decision,
                        actor, reason, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        kid,
                        new_rev,
                        snapshot_id,
                        sa.service_id,
                        sa.source_status,
                        sa.approved_status,
                        sa.approval_decision,
                        sa.actor,
                        sa.reason,
                        sa.decided_at,
                    ),
                )

            # Update lifecycle_state from 'proposed' to 'approved' if not already active
            if target_snap.lifecycle_state == "proposed":
                conn.execute(
                    "UPDATE pybim_knowledge_snapshots SET lifecycle_state = 'approved', approval_revision = ? WHERE snapshot_id = ?;",
                    (new_rev, snapshot_id),
                )

        return rev_record

    def activate_version(
        self,
        snapshot_id: str,
        *,
        approval_revision: Optional[int] = None,
        actor: str,
        reason: str = "",
    ) -> PybimKnowledgeSnapshot:
        """
        Atomically activate an approved knowledge snapshot + approval revision.
        Rejects unapproved or invalid versions without modifying the active version.
        """
        if not actor or not actor.strip():
            raise ValueError("Activation actor is required.")
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock, self._get_connection() as conn:
            snap_row = conn.execute(
                "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_id = ? LIMIT 1;",
                (snapshot_id,),
            ).fetchone()
            if not snap_row:
                raise ValueError(f"Cannot activate: snapshot '{snapshot_id}' not found.")

            target = self._hydrate_snapshot_row(snap_row)
            if target.provenance.source_schema != EXPECTED_CATALOG_SCHEMA:
                raise ValueError(f"Cannot activate invalid schema '{target.provenance.source_schema}'.")
            if not target.services:
                raise ValueError("Cannot activate snapshot with zero services.")

            kid = target.knowledge_id
            if approval_revision is None:
                rev_row = conn.execute(
                    """
                    SELECT * FROM pybim_knowledge_approval_revisions
                    WHERE knowledge_id = ? AND snapshot_id = ?
                    ORDER BY approval_revision DESC LIMIT 1;
                    """,
                    (kid, snapshot_id),
                ).fetchone()
            else:
                rev_row = conn.execute(
                    """
                    SELECT * FROM pybim_knowledge_approval_revisions
                    WHERE knowledge_id = ? AND approval_revision = ? AND snapshot_id = ?
                    LIMIT 1;
                    """,
                    (kid, approval_revision, snapshot_id),
                ).fetchone()

            if not rev_row:
                raise ValueError(
                    f"Cannot activate unapproved snapshot '{snapshot_id}': no matching commercial approval revision found."
                )
            chosen_rev = int(rev_row["approval_revision"])

            prev_row = conn.execute(
                "SELECT snapshot_id, approval_revision FROM pybim_knowledge_snapshots WHERE knowledge_id = ? AND is_active = 1 LIMIT 1;",
                (kid,),
            ).fetchone()
            prev_snap_id = prev_row["snapshot_id"] if prev_row else None
            prev_rev = int(prev_row["approval_revision"]) if prev_row and prev_row["approval_revision"] is not None else None

            if prev_snap_id and prev_snap_id != snapshot_id:
                conn.execute(
                    "UPDATE pybim_knowledge_snapshots SET is_active = 0, lifecycle_state = 'superseded' WHERE snapshot_id = ?;",
                    (prev_snap_id,),
                )
            elif prev_snap_id == snapshot_id:
                conn.execute(
                    "UPDATE pybim_knowledge_snapshots SET is_active = 0 WHERE snapshot_id = ?;",
                    (prev_snap_id,),
                )

            conn.execute(
                """
                UPDATE pybim_knowledge_snapshots
                SET is_active = 1, approval_revision = ?, lifecycle_state = 'active',
                    activated_at = ?, activated_by = ?
                WHERE snapshot_id = ?;
                """,
                (chosen_rev, now_iso, actor.strip(), snapshot_id),
            )
            conn.execute(
                """
                INSERT INTO pybim_knowledge_activation_history (
                    activation_id, knowledge_id, snapshot_id, version_number,
                    approval_revision, previous_snapshot_id, previous_approval_revision,
                    activated_by, activated_at, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    f"act_{uuid.uuid4().hex[:12]}",
                    kid,
                    snapshot_id,
                    target.version_number,
                    chosen_rev,
                    prev_snap_id,
                    prev_rev,
                    actor.strip(),
                    now_iso,
                    reason,
                ),
            )

            updated_row = conn.execute(
                "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_id = ? LIMIT 1;",
                (snapshot_id,),
            ).fetchone()
            return self._hydrate_snapshot_row(updated_row)

    def get_active_snapshot(self, knowledge_id: str = DEFAULT_KNOWLEDGE_ID) -> Optional[PybimKnowledgeSnapshot]:
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM pybim_knowledge_snapshots
                WHERE knowledge_id = ? AND is_active = 1
                ORDER BY version_number DESC, imported_at DESC LIMIT 1;
                """,
                (knowledge_id,),
            ).fetchone()
            if not row:
                return None
            return self._hydrate_snapshot_row(row)

    def get_snapshot(self, snapshot_id: str) -> Optional[PybimKnowledgeSnapshot]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM pybim_knowledge_snapshots WHERE snapshot_id = ? LIMIT 1;",
                (snapshot_id,),
            ).fetchone()
            if not row:
                return None
            return self._hydrate_snapshot_row(row)

    def list_snapshots(self, knowledge_id: str = DEFAULT_KNOWLEDGE_ID) -> List[PybimKnowledgeSnapshot]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pybim_knowledge_snapshots
                WHERE knowledge_id = ?
                ORDER BY version_number DESC, imported_at DESC;
                """,
                (knowledge_id,),
            ).fetchall()
            return [self._hydrate_snapshot_row(r) for r in rows]

    def get_approval_revision(
        self,
        approval_revision: int,
        *,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
    ) -> Optional[ApprovalRevisionRecord]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM pybim_knowledge_approval_revisions WHERE knowledge_id = ? AND approval_revision = ? LIMIT 1;",
                (knowledge_id, approval_revision),
            ).fetchone()
            if not row:
                return None
            return ApprovalRevisionRecord.model_validate_json(row["payload_json"])

    def get_active_approval_revision(
        self,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
    ) -> Optional[ApprovalRevisionRecord]:
        active = self.get_active_snapshot(knowledge_id)
        if not active:
            return None
        return self.get_approval_revision(active.approval_revision, knowledge_id=knowledge_id)

    def get_activation_history(
        self,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
    ) -> List[VersionActivationEvent]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pybim_knowledge_activation_history
                WHERE knowledge_id = ?
                ORDER BY activated_at DESC;
                """,
                (knowledge_id,),
            ).fetchall()
            return [
                VersionActivationEvent(
                    activation_id=r["activation_id"],
                    knowledge_id=r["knowledge_id"],
                    snapshot_id=r["snapshot_id"],
                    version_number=int(r["version_number"]),
                    approval_revision=int(r["approval_revision"]),
                    previous_snapshot_id=r["previous_snapshot_id"],
                    previous_approval_revision=int(r["previous_approval_revision"])
                    if r["previous_approval_revision"] is not None
                    else None,
                    activated_by=r["activated_by"],
                    activated_at=r["activated_at"],
                    reason=r["reason"],
                )
                for r in rows
            ]
