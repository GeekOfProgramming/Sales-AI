"""
sales_engine/research/research_budget.py
Authoritative durable research budget, adaptive cycle ceilings, per-attempt
reservations, durable nonce consumption, and single-use uncertain replay approval.

Monetary precision:
- All ceilings, estimates, reservations, and confirmed costs use exact integer
  micro-USD (1 USD = 1_000_000 micro-USD) to avoid floating-point comparison drift.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MIGRATION_VERSION = "02r_02e_v1"

MICRO_USD_PER_USD = 1_000_000

# Owner-approved adaptive cumulative research budget ceilings (micro-USD)
# PHASE-02M-03: Added future ADVANCED_MULTI_AI (USD 0.150) cumulative ceiling;
# operational default remains STANDARD (USD 0.010) and global BudgetLedger limits
# (USD 1.00/day, USD 15.00/month, USD 0.10/request) remain strictly enforced.
BUDGET_LEVELS_MICRO_USD: Dict[str, int] = {
    "STANDARD": 10_000,            # USD 0.010
    "EXTENDED": 25_000,            # USD 0.025
    "DEEP": 50_000,                # USD 0.050
    "ADVANCED_MULTI_AI": 150_000,  # USD 0.150
}
BUDGET_LEVEL_ORDER: Tuple[str, ...] = ("STANDARD", "EXTENDED", "DEEP")
BUDGET_LEVEL_ORDER_MULTI_AI: Tuple[str, ...] = ("STANDARD", "EXTENDED", "DEEP", "ADVANCED_MULTI_AI")
DEFAULT_BUDGET_LEVEL = "STANDARD"
MAX_CYCLE_MICRO_USD = BUDGET_LEVELS_MICRO_USD["DEEP"]                    # USD 0.050 (single-provider baseline)
MAX_MULTI_AI_CYCLE_MICRO_USD = BUDGET_LEVELS_MICRO_USD["ADVANCED_MULTI_AI"]  # USD 0.150 (multi-AI cumulative ceiling)

# STAB-05C-FIN: Configurable Versioned Research Budget Policy
LEGACY_POLICY_VERSION = "v1_legacy_baseline"
PROPOSED_V2_POLICY_VERSION = "v2_adaptive_proposed"
DEFAULT_MAX_CUSTOM_CAP_MICRO_USD = 500_000           # USD 0.500 default custom cap
HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD = 10_000_000  # USD 10.00 safety overflow ceiling

DEFAULT_GLOBAL_DAILY_LIMIT_MICRO_USD = 1_000_000     # USD 1.00
DEFAULT_GLOBAL_MONTHLY_LIMIT_MICRO_USD = 15_000_000  # USD 15.00
DEFAULT_PER_REQUEST_LIMIT_MICRO_USD = 100_000        # USD 0.10

PROPOSED_V2_PRESETS_MICRO_USD: Dict[str, int] = {
    "STANDARD": 50_000,   # USD 0.050
    "EXTENDED": 100_000,  # USD 0.100
    "DEEP": 150_000,      # USD 0.150
    "ADVANCED": 250_000,  # USD 0.250
    "INTENSIVE": 500_000, # USD 0.500
}


def _default_legacy_policy_dict() -> Dict[str, Any]:
    return {
        "policy_id": "pol_v1_legacy_baseline",
        "policy_version": LEGACY_POLICY_VERSION,
        "state": "ACTIVE",
        "default_company_level": DEFAULT_BUDGET_LEVEL,
        "presets_micro_usd": dict(BUDGET_LEVELS_MICRO_USD),
        "max_custom_cap_micro_usd": DEFAULT_MAX_CUSTOM_CAP_MICRO_USD,
        "allow_custom_authorization": True,
        "global_daily_limit_micro_usd": DEFAULT_GLOBAL_DAILY_LIMIT_MICRO_USD,
        "global_monthly_limit_micro_usd": DEFAULT_GLOBAL_MONTHLY_LIMIT_MICRO_USD,
        "per_request_limit_micro_usd": DEFAULT_PER_REQUEST_LIMIT_MICRO_USD,
        "created_by": "system_baseline",
        "activated_by": "system_baseline",
        "reason": "Preserved legacy Phase 2 baseline budget tiers and global caps",
        "created_at": "2026-12-16T00:00:00+00:00",
        "activated_at": "2026-12-16T00:00:00+00:00",
    }

# Valid reservation states
RESERVATION_RESERVED = "RESERVED"
RESERVATION_CONFIRMED = "CONFIRMED"
RESERVATION_RELEASED = "RELEASED"
RESERVATION_UNCERTAIN_USAGE = "UNCERTAIN_USAGE"


def usd_to_micro_ceil(amount_usd: float | Decimal) -> int:
    """Conservatively convert USD to integer micro-USD (ceiling, never underestimates)."""
    d = Decimal(str(amount_usd))
    if d <= Decimal("0"):
        return 0
    return int((d * Decimal(MICRO_USD_PER_USD)).to_integral_value(rounding=ROUND_CEILING))


def usd_to_micro_floor(amount_usd: float | Decimal) -> int:
    """Conservatively convert a USD ceiling/cap to integer micro-USD (floor, never exceeds cap)."""
    d = Decimal(str(amount_usd))
    if d <= Decimal("0"):
        return 0
    return int((d * Decimal(MICRO_USD_PER_USD)).to_integral_value(rounding=ROUND_FLOOR))


def usd_to_micro_exact(amount_usd: float | Decimal) -> int:
    """Conservatively and deterministically convert confirmed USD cost to integer micro-USD (ceiling)."""
    d = Decimal(str(amount_usd))
    if d <= Decimal("0"):
        return 0
    return int((d * Decimal(MICRO_USD_PER_USD)).to_integral_value(rounding=ROUND_CEILING))


def calculate_cost_micro_usd(
    input_tokens: int,
    output_tokens: int,
    provider: str,
    model: Optional[str] = None,
) -> int:
    """
    Deterministic, conservative integer micro-USD cost calculation using Decimal arithmetic.
    Avoids binary float drift and rounds fractional micro-USD upward (ROUND_CEILING) so
    non-zero token usage is never silently rounded down to 0 micro-USD.
    """
    from sales_engine.research.pricing_config import get_model_pricing

    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    if in_tok == 0 and out_tok == 0:
        return 0
    pricing = get_model_pricing(provider, model)
    # Pricing is USD per 1,000,000 tokens == micro-USD per 1 token!
    total_micro = (
        Decimal(in_tok) * Decimal(str(pricing.input_usd_per_1m))
        + Decimal(out_tok) * Decimal(str(pricing.output_usd_per_1m))
    )
    if total_micro <= Decimal("0"):
        return 0
    return int(total_micro.to_integral_value(rounding=ROUND_CEILING))


def micro_to_usd(micro_usd: int) -> float:
    """Convert integer micro-USD to float USD for display/compatibility."""
    return float(Decimal(int(micro_usd)) / Decimal(MICRO_USD_PER_USD))


def next_eligible_budget_level(current_level: str, *, include_multi_ai: bool = False) -> Optional[str]:
    """Return the next higher adaptive budget tier, or None if already at ceiling."""
    order = BUDGET_LEVEL_ORDER_MULTI_AI if include_multi_ai else BUDGET_LEVEL_ORDER
    lvl = (current_level or DEFAULT_BUDGET_LEVEL).upper()
    if lvl not in order:
        return None
    idx = order.index(lvl)
    if idx + 1 < len(order):
        return order[idx + 1]
    return None


def level_for_cap_micro(cap_micro: int, *, include_multi_ai: bool = False) -> str:
    """Resolve the lowest tier name >= cap_micro."""
    order = BUDGET_LEVEL_ORDER_MULTI_AI if include_multi_ai else BUDGET_LEVEL_ORDER
    for lvl in order:
        if cap_micro <= BUDGET_LEVELS_MICRO_USD[lvl]:
            return lvl
    return order[-1]


@dataclass(frozen=True)
class ResearchBudgetCycle:
    cycle_id: str
    candidate_id: str
    status: str
    budget_level: str
    authorized_cap_micro_usd: int
    legacy_adopted: bool
    legacy_confirmed_micro_usd: int
    legacy_has_unbounded_exposure: bool
    created_by: str
    created_at: str
    updated_at: str
    closed_at: Optional[str] = None


def apply_research_budget_migrations(conn: sqlite3.Connection) -> None:
    """
    Transactional, versioned, idempotent additive migration for durable
    research budget cycles, per-attempt reservations, authorization history,
    explicit uncertain replay approvals, and durable auth nonces.

    No destructive changes, no table rebuilds, no deletion of historical rows.
    """
    in_tx = conn.in_transaction
    if not in_tx:
        conn.execute("BEGIN IMMEDIATE;")
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_budget_cycles (
                cycle_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                status TEXT NOT NULL,
                budget_level TEXT NOT NULL,
                authorized_cap_micro_usd INTEGER NOT NULL,
                legacy_adopted INTEGER NOT NULL DEFAULT 0,
                legacy_confirmed_micro_usd INTEGER NOT NULL DEFAULT 0,
                legacy_has_unbounded_exposure INTEGER NOT NULL DEFAULT 0,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_cycle_per_candidate
                ON research_budget_cycles (candidate_id)
                WHERE status = 'ACTIVE';
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_budget_cycles_candidate
                ON research_budget_cycles (candidate_id, created_at DESC);
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_budget_authorizations (
                auth_event_id TEXT PRIMARY KEY,
                cycle_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                previous_level TEXT,
                new_level TEXT NOT NULL,
                previous_cap_micro_usd INTEGER NOT NULL,
                new_cap_micro_usd INTEGER NOT NULL,
                operator_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (cycle_id) REFERENCES research_budget_cycles(cycle_id)
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_budget_auth_cycle
                ON research_budget_authorizations (cycle_id, created_at ASC);
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_attempt_reservations (
                reservation_id TEXT PRIMARY KEY,
                attempt_key TEXT NOT NULL UNIQUE,
                cycle_id TEXT NOT NULL,
                analysis_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_hash TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                authorization_ref TEXT,
                global_reservation_id TEXT,
                estimated_max_micro_usd INTEGER NOT NULL,
                confirmed_micro_usd INTEGER,
                confirmed_input_tokens INTEGER,
                confirmed_output_tokens INTEGER,
                status TEXT NOT NULL,
                usage_certainty TEXT NOT NULL,
                outcome_reason TEXT,
                replay_of_reservation_id TEXT,
                replay_approval_id TEXT,
                created_at TEXT NOT NULL,
                settled_at TEXT,
                FOREIGN KEY (cycle_id) REFERENCES research_budget_cycles(cycle_id)
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_attempt_res_cycle_status
                ON research_attempt_reservations (cycle_id, status);
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_attempt_res_chunk
                ON research_attempt_reservations (candidate_id, snapshot_id, chunk_index, chunk_hash);
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_uncertain_replay_approvals (
                approval_id TEXT PRIMARY KEY,
                cycle_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                uncertain_reservation_id TEXT NOT NULL,
                disclosed_exposure_micro_usd INTEGER NOT NULL,
                operator_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                nonce TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                consumed_at TEXT,
                consumed_by_reservation_id TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (cycle_id) REFERENCES research_budget_cycles(cycle_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS consumed_auth_nonces (
                nonce TEXT PRIMARY KEY,
                cycle_id TEXT,
                candidate_id TEXT,
                operation TEXT NOT NULL,
                operator_id TEXT,
                approved_cap_micro_usd INTEGER,
                consumed_at TEXT NOT NULL
            );
            """
        )

        # Additive columns on company_analysis_records (if table exists)
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='company_analysis_records';"
        ).fetchone()
        if tbl:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
            if "cycle_id" not in cols:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN cycle_id TEXT;")
            if "budget_level" not in cols:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN budget_level TEXT;")
            if "authorized_cap_micro_usd" not in cols:
                conn.execute("ALTER TABLE company_analysis_records ADD COLUMN authorized_cap_micro_usd INTEGER;")

        # STAB-05C-FIN: Versioned configurable research budget policies & audit trail (idempotent additive)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_budget_policies (
                policy_id TEXT PRIMARY KEY,
                policy_version TEXT NOT NULL,
                state TEXT NOT NULL,
                default_company_level TEXT NOT NULL,
                presets_json TEXT NOT NULL,
                max_custom_cap_micro_usd INTEGER NOT NULL,
                allow_custom_authorization INTEGER NOT NULL DEFAULT 1,
                global_daily_limit_micro_usd INTEGER NOT NULL,
                global_monthly_limit_micro_usd INTEGER NOT NULL,
                per_request_limit_micro_usd INTEGER NOT NULL,
                created_by TEXT NOT NULL,
                activated_by TEXT,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                activated_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_budget_policies_state
                ON research_budget_policies (state, created_at DESC);
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_budget_policy_audit (
                audit_id TEXT PRIMARY KEY,
                policy_id TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                action TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        # Additive policy_version provenance columns on cycles & authorizations (preserves all existing rows)
        cyc_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_budget_cycles);").fetchall()}
        if "policy_version" not in cyc_cols:
            conn.execute("ALTER TABLE research_budget_cycles ADD COLUMN policy_version TEXT;")
        auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_budget_authorizations);").fetchall()}
        if "policy_version" not in auth_cols:
            conn.execute("ALTER TABLE research_budget_authorizations ADD COLUMN policy_version TEXT;")

        # Seed active v1_legacy_baseline policy ONLY if no ACTIVE policy exists (never alters existing cycles!)
        has_active_pol = conn.execute(
            "SELECT 1 FROM research_budget_policies WHERE state = 'ACTIVE' LIMIT 1;"
        ).fetchone()
        now_iso = datetime.now(timezone.utc).isoformat()
        if not has_active_pol:
            lp = _default_legacy_policy_dict()
            conn.execute(
                """
                INSERT OR IGNORE INTO research_budget_policies (
                    policy_id, policy_version, state, default_company_level,
                    presets_json, max_custom_cap_micro_usd, allow_custom_authorization,
                    global_daily_limit_micro_usd, global_monthly_limit_micro_usd,
                    per_request_limit_micro_usd, created_by, activated_by,
                    reason, created_at, activated_at
                ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    lp["policy_id"],
                    lp["policy_version"],
                    lp["default_company_level"],
                    json.dumps(lp["presets_micro_usd"], sort_keys=True),
                    lp["max_custom_cap_micro_usd"],
                    1 if lp["allow_custom_authorization"] else 0,
                    lp["global_daily_limit_micro_usd"],
                    lp["global_monthly_limit_micro_usd"],
                    lp["per_request_limit_micro_usd"],
                    lp["created_by"],
                    lp["activated_by"],
                    lp["reason"],
                    now_iso,
                    now_iso,
                ),
            )

        conn.execute(
            """
            INSERT OR IGNORE INTO research_schema_migrations (version, applied_at)
            VALUES (?, ?);
            """,
            (MIGRATION_VERSION, now_iso),
        )
        if not in_tx:
            conn.commit()
    except Exception:
        if not in_tx:
            conn.rollback()
        raise


def _row_to_cycle(row: sqlite3.Row) -> ResearchBudgetCycle:
    return ResearchBudgetCycle(
        cycle_id=row["cycle_id"],
        candidate_id=row["candidate_id"],
        status=row["status"],
        budget_level=row["budget_level"],
        authorized_cap_micro_usd=int(row["authorized_cap_micro_usd"]),
        legacy_adopted=bool(row["legacy_adopted"]),
        legacy_confirmed_micro_usd=int(row["legacy_confirmed_micro_usd"]),
        legacy_has_unbounded_exposure=bool(row["legacy_has_unbounded_exposure"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        closed_at=row["closed_at"],
    )


_PROVEN_NON_CHARGEABLE_LEGACY_MARKERS: Tuple[str, ...] = (
    "HTTP 401",
    "HTTP 403",
    "HTTP 400",
    "HTTP 404",
    "HTTP 422",
    "NOT_CONFIGURED",
    "CONNECT_TIMEOUT",
    "CONNECT_ERROR",
    "PROVIDER_COOLDOWN_ACTIVE",
    "RESEARCH_BUDGET_EXHAUSTED",
    "FINANCIAL_BUDGET_EXHAUSTED",
    "QUOTA_EXHAUSTED",
)


def _compute_legacy_exposure(conn: sqlite3.Connection, candidate_id: str) -> Tuple[bool, int, bool]:
    """
    Deterministically inspect historical analysis_chunk_attempts for legacy adoption:
    - Sums trustworthy COMPLETED / TRUNCATED / SCHEMA_INVALID / FAILED attempt costs
      without fabricating reservations.
    - Preserves historical costs even when they exceed the new $0.050 cycle ceiling.
    - Flags unbounded exposure if any historical UNCERTAIN_TIMEOUT exists or any
      historical attempt has unknown (NULL or negative) cost where non-chargeable
      pre-execution rejection cannot be established safely.
    Returns (has_legacy_rows, legacy_confirmed_micro_usd, legacy_has_unbounded_exposure).
    """
    tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='analysis_chunk_attempts';"
    ).fetchone()
    if not tbl:
        return False, 0, False

    rows = conn.execute(
        """
        SELECT status, cost_estimate, input_tokens, output_tokens, error_message
        FROM analysis_chunk_attempts
        WHERE candidate_id = ?;
        """,
        (candidate_id,),
    ).fetchall()
    if not rows:
        return False, 0, False

    confirmed_micro = 0
    unbounded = False
    for r in rows:
        status = (r[0] or "").upper()
        cost_est = r[1]
        in_tok = r[2]
        out_tok = r[3]
        err_msg = str(r[4] or "").upper()

        if status in ("COMPLETED", "TRUNCATED", "SCHEMA_INVALID"):
            if cost_est is not None and float(cost_est) >= 0.0:
                confirmed_micro += usd_to_micro_ceil(cost_est)
            else:
                unbounded = True
        elif status == "UNCERTAIN_TIMEOUT":
            unbounded = True
        elif status == "FAILED":
            if cost_est is not None and float(cost_est) >= 0.0:
                confirmed_micro += usd_to_micro_ceil(cost_est)
            elif any(marker in err_msg for marker in _PROVEN_NON_CHARGEABLE_LEGACY_MARKERS):
                continue
            elif in_tok == 0 and out_tok == 0 and "PRE_DISPATCH" in err_msg:
                continue
            else:
                unbounded = True
        else:
            # Unknown legacy attempt status: fail closed unless non-negative cost recorded
            if cost_est is not None and float(cost_est) >= 0.0:
                confirmed_micro += usd_to_micro_ceil(cost_est)
            else:
                unbounded = True
    return True, confirmed_micro, unbounded


class ResearchBudgetStore:
    """
    Durable SQLite store for adaptive research budget cycles, per-attempt
    reservations, authorization audit history, durable nonces, and explicit
    single-use uncertain replay approvals.

    Uses the same SQLite database file as ResearchSnapshotStore so cycle state
    and chunk checkpoints share one durable database without competing ledgers.
    """

    def __init__(self, db_path: str, *, apply_migrations: bool = True):
        self.db_path = db_path
        if apply_migrations:
            with self._connect() as conn:
                apply_research_budget_migrations(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def get_or_create_active_cycle(
        self,
        candidate_id: str,
        *,
        operator_id: str = "system",
        initial_level: str = DEFAULT_BUDGET_LEVEL,
    ) -> ResearchBudgetCycle:
        """
        Return the single ACTIVE research cycle for candidate_id, or atomically
        create one (performing deterministic, idempotent legacy adoption if
        historical attempts exist).
        """
        lvl = (initial_level or DEFAULT_BUDGET_LEVEL).upper()
        if lvl not in BUDGET_LEVELS_MICRO_USD:
            raise ValueError(f"Unsupported budget level: {initial_level!r}")
        cap_micro = BUDGET_LEVELS_MICRO_USD[lvl]

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT * FROM research_budget_cycles
                    WHERE candidate_id = ? AND status = 'ACTIVE'
                    LIMIT 1;
                    """,
                    (candidate_id,),
                ).fetchone()
                if row:
                    conn.commit()
                    return _row_to_cycle(row)

                has_legacy, legacy_confirmed, legacy_unbounded = _compute_legacy_exposure(conn, candidate_id)
                now_iso = datetime.now(timezone.utc).isoformat()
                cycle_id = f"cyc_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO research_budget_cycles (
                        cycle_id, candidate_id, status, budget_level,
                        authorized_cap_micro_usd, legacy_adopted,
                        legacy_confirmed_micro_usd, legacy_has_unbounded_exposure,
                        created_by, created_at, updated_at, closed_at
                    ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, NULL);
                    """,
                    (
                        cycle_id,
                        candidate_id,
                        lvl,
                        cap_micro,
                        1 if has_legacy else 0,
                        legacy_confirmed,
                        1 if legacy_unbounded else 0,
                        operator_id,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO research_budget_authorizations (
                        auth_event_id, cycle_id, candidate_id,
                        previous_level, new_level,
                        previous_cap_micro_usd, new_cap_micro_usd,
                        operator_id, reason, created_at
                    ) VALUES (?, ?, ?, NULL, ?, 0, ?, ?, ?, ?);
                    """,
                    (
                        f"bauth_{uuid.uuid4().hex[:12]}",
                        cycle_id,
                        candidate_id,
                        lvl,
                        cap_micro,
                        operator_id,
                        "Initial research cycle budget authorization"
                        + (" (legacy history adopted)" if has_legacy else ""),
                        now_iso,
                    ),
                )
                created = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                conn.commit()
                return _row_to_cycle(created)
            except Exception:
                conn.rollback()
                raise

    # ------------------------------------------------------------------
    # STAB-05C-FIN: Versioned Configurable Budget Policy Management
    # ------------------------------------------------------------------

    def _row_to_policy_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        presets = json.loads(row["presets_json"] or "{}")
        return {
            "policy_id": row["policy_id"],
            "policy_version": row["policy_version"],
            "state": row["state"],
            "default_company_level": row["default_company_level"],
            "presets_micro_usd": {str(k).upper(): int(v) for k, v in presets.items()},
            "max_custom_cap_micro_usd": int(row["max_custom_cap_micro_usd"]),
            "max_custom_cap_usd": micro_to_usd(int(row["max_custom_cap_micro_usd"])),
            "allow_custom_authorization": bool(row["allow_custom_authorization"]),
            "global_daily_limit_micro_usd": int(row["global_daily_limit_micro_usd"]),
            "global_daily_limit_usd": micro_to_usd(int(row["global_daily_limit_micro_usd"])),
            "global_monthly_limit_micro_usd": int(row["global_monthly_limit_micro_usd"]),
            "global_monthly_limit_usd": micro_to_usd(int(row["global_monthly_limit_micro_usd"])),
            "per_request_limit_micro_usd": int(row["per_request_limit_micro_usd"]),
            "per_request_limit_usd": micro_to_usd(int(row["per_request_limit_micro_usd"])),
            "created_by": row["created_by"],
            "activated_by": row["activated_by"],
            "reason": row["reason"],
            "created_at": row["created_at"],
            "activated_at": row["activated_at"],
        }

    def get_active_budget_policy(self) -> Dict[str, Any]:
        """Strictly read-only lookup of the active versioned research budget policy."""
        try:
            with self._connect() as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_budget_policies';"
                ).fetchone()
                if has_tbl:
                    row = conn.execute(
                        "SELECT * FROM research_budget_policies WHERE state = 'ACTIVE' ORDER BY activated_at DESC, created_at DESC LIMIT 1;"
                    ).fetchone()
                    if row:
                        return self._row_to_policy_dict(row)
        except Exception:
            pass
        lp = _default_legacy_policy_dict()
        lp["max_custom_cap_usd"] = micro_to_usd(lp["max_custom_cap_micro_usd"])
        lp["global_daily_limit_usd"] = micro_to_usd(lp["global_daily_limit_micro_usd"])
        lp["global_monthly_limit_usd"] = micro_to_usd(lp["global_monthly_limit_micro_usd"])
        lp["per_request_limit_usd"] = micro_to_usd(lp["per_request_limit_micro_usd"])
        return lp

    def get_draft_budget_policy(self) -> Optional[Dict[str, Any]]:
        """Strictly read-only lookup of the latest DRAFT budget policy, if any."""
        try:
            with self._connect() as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_budget_policies';"
                ).fetchone()
                if not has_tbl:
                    return None
                row = conn.execute(
                    "SELECT * FROM research_budget_policies WHERE state = 'DRAFT' ORDER BY created_at DESC LIMIT 1;"
                ).fetchone()
                return self._row_to_policy_dict(row) if row else None
        except Exception:
            return None

    def list_budget_policy_audit(self, limit: int = 25) -> List[Dict[str, Any]]:
        try:
            with self._connect() as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_budget_policy_audit';"
                ).fetchone()
                if not has_tbl:
                    return []
                rows = conn.execute(
                    "SELECT * FROM research_budget_policy_audit ORDER BY created_at DESC LIMIT ?;",
                    (max(1, int(limit)),),
                ).fetchall()
                return [dict(r) for r in rows]
        except Exception:
            return []

    @staticmethod
    def _validate_policy_values(
        *,
        policy_version: str,
        presets_micro_usd: Dict[str, int],
        default_company_level: str,
        max_custom_cap_micro_usd: int,
        global_daily_limit_micro_usd: int,
        global_monthly_limit_micro_usd: int,
        per_request_limit_micro_usd: int,
    ) -> Tuple[str, Dict[str, int], str]:
        ver = (policy_version or "").strip()
        if not ver or len(ver) > 64:
            raise ValueError("Policy version must be a non-empty string (<= 64 chars).")
        if not isinstance(presets_micro_usd, dict) or not presets_micro_usd:
            raise ValueError("At least one company budget preset is required.")
        clean_presets: Dict[str, int] = {}
        for k, v in presets_micro_usd.items():
            name = str(k or "").strip().upper()
            if not name or name == "CUSTOM":
                raise ValueError(f"Invalid preset name: {k!r}")
            val = int(v)
            if val <= 0 or val > HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD:
                raise ValueError(f"Preset {name} cap ({val} micro-USD) is out of allowed bounds (1..{HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD}).")
            clean_presets[name] = val
        def_lvl = (default_company_level or "").strip().upper()
        if def_lvl not in clean_presets:
            raise ValueError(f"Default company level '{def_lvl}' must exist in presets: {sorted(clean_presets.keys())}.")
        if max_custom_cap_micro_usd <= 0 or max_custom_cap_micro_usd > HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD:
            raise ValueError(f"max_custom_cap_micro_usd ({max_custom_cap_micro_usd}) out of bounds.")
        if per_request_limit_micro_usd <= 0 or global_daily_limit_micro_usd <= 0 or global_monthly_limit_micro_usd <= 0:
            raise ValueError("Global daily, monthly, and per-request limits must be positive integer micro-USD.")
        if per_request_limit_micro_usd > global_daily_limit_micro_usd:
            raise ValueError("Per-request limit cannot exceed global daily limit.")
        if global_daily_limit_micro_usd > global_monthly_limit_micro_usd:
            raise ValueError("Global daily limit cannot exceed global monthly limit.")
        return ver, clean_presets, def_lvl

    def save_draft_budget_policy(
        self,
        *,
        policy_version: str,
        presets_micro_usd: Dict[str, int],
        default_company_level: str,
        max_custom_cap_micro_usd: int,
        allow_custom_authorization: bool = True,
        global_daily_limit_micro_usd: int = DEFAULT_GLOBAL_DAILY_LIMIT_MICRO_USD,
        global_monthly_limit_micro_usd: int = DEFAULT_GLOBAL_MONTHLY_LIMIT_MICRO_USD,
        per_request_limit_micro_usd: int = DEFAULT_PER_REQUEST_LIMIT_MICRO_USD,
        actor_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Validate and persist a DRAFT versioned budget policy without activating it."""
        if not actor_id or not actor_id.strip():
            raise ValueError("Authenticated admin actor_id is required.")
        if not reason or not reason.strip():
            raise ValueError("Explicit reason is required for policy draft.")
        ver, clean_presets, def_lvl = self._validate_policy_values(
            policy_version=policy_version,
            presets_micro_usd=presets_micro_usd,
            default_company_level=default_company_level,
            max_custom_cap_micro_usd=int(max_custom_cap_micro_usd),
            global_daily_limit_micro_usd=int(global_daily_limit_micro_usd),
            global_monthly_limit_micro_usd=int(global_monthly_limit_micro_usd),
            per_request_limit_micro_usd=int(per_request_limit_micro_usd),
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        pid = f"pol_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                # Supersede any prior unactivated DRAFT
                conn.execute("UPDATE research_budget_policies SET state = 'ARCHIVED' WHERE state = 'DRAFT';")
                conn.execute(
                    """
                    INSERT INTO research_budget_policies (
                        policy_id, policy_version, state, default_company_level,
                        presets_json, max_custom_cap_micro_usd, allow_custom_authorization,
                        global_daily_limit_micro_usd, global_monthly_limit_micro_usd,
                        per_request_limit_micro_usd, created_by, activated_by,
                        reason, created_at, activated_at
                    ) VALUES (?, ?, 'DRAFT', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL);
                    """,
                    (
                        pid, ver, def_lvl, json.dumps(clean_presets, sort_keys=True),
                        int(max_custom_cap_micro_usd), 1 if allow_custom_authorization else 0,
                        int(global_daily_limit_micro_usd), int(global_monthly_limit_micro_usd),
                        int(per_request_limit_micro_usd), actor_id.strip(), reason.strip(), now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO research_budget_policy_audit (
                        audit_id, policy_id, policy_version, action, actor_id, reason, payload_json, created_at
                    ) VALUES (?, ?, ?, 'SAVE_DRAFT', ?, ?, ?, ?);
                    """,
                    (
                        f"paud_{uuid.uuid4().hex[:12]}", pid, ver, actor_id.strip(), reason.strip(),
                        json.dumps({"presets_micro_usd": clean_presets, "default_company_level": def_lvl, "max_custom_cap_micro_usd": int(max_custom_cap_micro_usd)}, sort_keys=True),
                        now_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM research_budget_policies WHERE policy_id = ?;", (pid,)).fetchone()
                conn.commit()
                return self._row_to_policy_dict(row)
            except Exception:
                conn.rollback()
                raise

    def activate_draft_budget_policy(
        self,
        *,
        policy_id: str,
        actor_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        """
        Promote a validated DRAFT policy to ACTIVE with audit provenance.
        NEVER modifies existing research_budget_cycles ceilings or historical reservations!
        """
        if not actor_id or not actor_id.strip():
            raise ValueError("Authenticated admin actor_id is required to activate a policy.")
        if not reason or not reason.strip():
            raise ValueError("Explicit activation reason is required.")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                draft = conn.execute(
                    "SELECT * FROM research_budget_policies WHERE policy_id = ? AND state = 'DRAFT';",
                    (policy_id,),
                ).fetchone()
                if not draft:
                    raise ValueError(f"Draft budget policy not found or not in DRAFT state: {policy_id}")
                d_dict = self._row_to_policy_dict(draft)
                self._validate_policy_values(
                    policy_version=d_dict["policy_version"],
                    presets_micro_usd=d_dict["presets_micro_usd"],
                    default_company_level=d_dict["default_company_level"],
                    max_custom_cap_micro_usd=d_dict["max_custom_cap_micro_usd"],
                    global_daily_limit_micro_usd=d_dict["global_daily_limit_micro_usd"],
                    global_monthly_limit_micro_usd=d_dict["global_monthly_limit_micro_usd"],
                    per_request_limit_micro_usd=d_dict["per_request_limit_micro_usd"],
                )
                conn.execute("UPDATE research_budget_policies SET state = 'ARCHIVED' WHERE state = 'ACTIVE';")
                conn.execute(
                    """
                    UPDATE research_budget_policies
                    SET state = 'ACTIVE', activated_by = ?, activated_at = ?
                    WHERE policy_id = ?;
                    """,
                    (actor_id.strip(), now_iso, policy_id),
                )
                conn.execute(
                    """
                    INSERT INTO research_budget_policy_audit (
                        audit_id, policy_id, policy_version, action, actor_id, reason, payload_json, created_at
                    ) VALUES (?, ?, ?, 'ACTIVATE_POLICY', ?, ?, ?, ?);
                    """,
                    (
                        f"paud_{uuid.uuid4().hex[:12]}", policy_id, d_dict["policy_version"],
                        actor_id.strip(), reason.strip(), json.dumps(d_dict, sort_keys=True), now_iso,
                    ),
                )
                active_row = conn.execute("SELECT * FROM research_budget_policies WHERE policy_id = ?;", (policy_id,)).fetchone()
                conn.commit()
                return self._row_to_policy_dict(active_row)
            except Exception:
                conn.rollback()
                raise

    def authorize_custom_cycle_budget(
        self,
        cycle_id: str,
        *,
        new_cap_micro_usd: int,
        operator_id: str,
        reason: str,
        new_level: str = "CUSTOM",
    ) -> ResearchBudgetCycle:
        """
        STAB-05C-FIN: Explicitly authorize a custom cumulative ceiling (integer micro-USD)
        for an active company cycle, subject to active policy max_custom_cap_micro_usd.
        Replaces cumulative ceiling (includes all historical confirmed & uncertain exposure).
        Rejects unauthorized actors, negative/invalid/overflowing values, and reductions.
        """
        if not operator_id or not operator_id.strip():
            raise ValueError("Authenticated operator_id is required for custom budget authorization.")
        if not reason or not reason.strip():
            raise ValueError("Explicit auditable reason is required for custom budget authorization.")
        if not isinstance(new_cap_micro_usd, int) or isinstance(new_cap_micro_usd, bool):
            raise ValueError("new_cap_micro_usd must be an exact integer micro-USD amount.")

        active_pol = self.get_active_budget_policy()
        if not active_pol.get("allow_custom_authorization", True) and new_level.upper() == "CUSTOM":
            raise ValueError("Custom company budget authorization is disabled by the active financial policy.")
        max_allowed = min(
            int(active_pol.get("max_custom_cap_micro_usd", DEFAULT_MAX_CUSTOM_CAP_MICRO_USD)),
            HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD,
        )
        if new_cap_micro_usd <= 0:
            raise ValueError("Requested budget ceiling must be strictly positive.")
        if new_cap_micro_usd > max_allowed:
            raise ValueError(
                f"Requested ceiling (${micro_to_usd(new_cap_micro_usd):.6f}) exceeds active policy maximum "
                f"(${micro_to_usd(max_allowed):.6f})."
            )

        lvl = (new_level or "CUSTOM").strip().upper()
        pol_ver = active_pol.get("policy_version") or LEGACY_POLICY_VERSION

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                if not row:
                    raise ValueError(f"Research budget cycle not found: {cycle_id}")
                if row["status"] != "ACTIVE":
                    raise ValueError(f"Cannot authorize budget on non-active cycle '{cycle_id}' (status={row['status']}).")

                prev_level = row["budget_level"]
                prev_cap = int(row["authorized_cap_micro_usd"])
                # Compute protected exposure (confirmed + active reserved + historical uncertain)
                res_rows = conn.execute(
                    "SELECT status, estimated_max_micro_usd, confirmed_micro_usd FROM research_attempt_reservations WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchall()
                conf_sum = int(row["legacy_confirmed_micro_usd"] or 0) + sum(
                    int(r["confirmed_micro_usd"] or 0) for r in res_rows if r["status"] == RESERVATION_CONFIRMED
                )
                unsettled_sum = sum(
                    int(r["estimated_max_micro_usd"] or 0)
                    for r in res_rows
                    if r["status"] in (RESERVATION_RESERVED, RESERVATION_UNCERTAIN_USAGE)
                )
                protected_exposure = conf_sum + unsettled_sum

                if new_cap_micro_usd <= prev_cap:
                    raise ValueError(
                        f"New cumulative ceiling (${micro_to_usd(new_cap_micro_usd):.6f}) must exceed current ceiling "
                        f"(${micro_to_usd(prev_cap):.6f})."
                    )
                if new_cap_micro_usd < protected_exposure:
                    raise ValueError(
                        f"New cumulative ceiling (${micro_to_usd(new_cap_micro_usd):.6f}) cannot be below protected "
                        f"historical exposure (${micro_to_usd(protected_exposure):.6f})."
                    )

                now_iso = datetime.now(timezone.utc).isoformat()
                cyc_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_budget_cycles);").fetchall()}
                if "policy_version" in cyc_cols:
                    conn.execute(
                        """
                        UPDATE research_budget_cycles
                        SET budget_level = ?, authorized_cap_micro_usd = ?, policy_version = ?, updated_at = ?
                        WHERE cycle_id = ?;
                        """,
                        (lvl, new_cap_micro_usd, pol_ver, now_iso, cycle_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE research_budget_cycles
                        SET budget_level = ?, authorized_cap_micro_usd = ?, updated_at = ?
                        WHERE cycle_id = ?;
                        """,
                        (lvl, new_cap_micro_usd, now_iso, cycle_id),
                    )

                auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_budget_authorizations);").fetchall()}
                if "policy_version" in auth_cols:
                    conn.execute(
                        """
                        INSERT INTO research_budget_authorizations (
                            auth_event_id, cycle_id, candidate_id,
                            previous_level, new_level,
                            previous_cap_micro_usd, new_cap_micro_usd,
                            operator_id, reason, created_at, policy_version
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            f"bauth_{uuid.uuid4().hex[:12]}",
                            cycle_id,
                            row["candidate_id"],
                            prev_level,
                            lvl,
                            prev_cap,
                            new_cap_micro_usd,
                            operator_id.strip(),
                            reason.strip(),
                            now_iso,
                            pol_ver,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO research_budget_authorizations (
                            auth_event_id, cycle_id, candidate_id,
                            previous_level, new_level,
                            previous_cap_micro_usd, new_cap_micro_usd,
                            operator_id, reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            f"bauth_{uuid.uuid4().hex[:12]}",
                            cycle_id,
                            row["candidate_id"],
                            prev_level,
                            lvl,
                            prev_cap,
                            new_cap_micro_usd,
                            operator_id.strip(),
                            reason.strip(),
                            now_iso,
                        ),
                    )
                updated = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                conn.commit()
                return _row_to_cycle(updated)
            except Exception:
                conn.rollback()
                raise

    def upgrade_cycle_budget(
        self,
        cycle_id: str,
        *,
        new_level: str,
        operator_id: str,
        reason: str,
    ) -> ResearchBudgetCycle:
        """
        Explicitly raise an active cycle's cumulative ceiling to a preset level
        defined in the active versioned budget policy (or preserved legacy tier).
        Replaces the ceiling (never adds a second independent budget).
        """
        lvl = (new_level or "").strip().upper()
        active_pol = self.get_active_budget_policy()
        presets = dict(active_pol.get("presets_micro_usd") or BUDGET_LEVELS_MICRO_USD)
        if lvl in presets:
            new_cap = int(presets[lvl])
        elif lvl in BUDGET_LEVELS_MICRO_USD:
            new_cap = int(BUDGET_LEVELS_MICRO_USD[lvl])
        else:
            raise ValueError(f"Unsupported budget level: {new_level!r}")
        return self.authorize_custom_cycle_budget(
            cycle_id,
            new_cap_micro_usd=new_cap,
            operator_id=operator_id,
            reason=reason,
            new_level=lvl,
        )

    def start_new_cycle(
        self,
        candidate_id: str,
        *,
        operator_id: str,
        reason: str,
        initial_level: str = DEFAULT_BUDGET_LEVEL,
    ) -> ResearchBudgetCycle:
        """
        Explicitly close any active cycle for candidate_id (retaining all history)
        and open a genuinely new cycle at initial_level.
        """
        if not operator_id or not operator_id.strip():
            raise ValueError("Authenticated operator_id is required to start a new research cycle.")
        if not reason or not reason.strip():
            raise ValueError("Explicit reason is required to start a new research cycle.")
        lvl = (initial_level or DEFAULT_BUDGET_LEVEL).upper()
        if lvl not in BUDGET_LEVELS_MICRO_USD:
            raise ValueError(f"Unsupported budget level: {initial_level!r}")
        cap_micro = BUDGET_LEVELS_MICRO_USD[lvl]

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE research_budget_cycles
                    SET status = 'CLOSED', updated_at = ?, closed_at = ?
                    WHERE candidate_id = ? AND status = 'ACTIVE';
                    """,
                    (now_iso, now_iso, candidate_id),
                )
                cycle_id = f"cyc_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO research_budget_cycles (
                        cycle_id, candidate_id, status, budget_level,
                        authorized_cap_micro_usd, legacy_adopted,
                        legacy_confirmed_micro_usd, legacy_has_unbounded_exposure,
                        created_by, created_at, updated_at, closed_at
                    ) VALUES (?, ?, 'ACTIVE', ?, ?, 0, 0, 0, ?, ?, ?, NULL);
                    """,
                    (cycle_id, candidate_id, lvl, cap_micro, operator_id.strip(), now_iso, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO research_budget_authorizations (
                        auth_event_id, cycle_id, candidate_id,
                        previous_level, new_level,
                        previous_cap_micro_usd, new_cap_micro_usd,
                        operator_id, reason, created_at
                    ) VALUES (?, ?, ?, NULL, ?, 0, ?, ?, ?, ?);
                    """,
                    (
                        f"bauth_{uuid.uuid4().hex[:12]}",
                        cycle_id,
                        candidate_id,
                        lvl,
                        cap_micro,
                        operator_id.strip(),
                        reason.strip(),
                        now_iso,
                    ),
                )
                created = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                conn.commit()
                return _row_to_cycle(created)
            except Exception:
                conn.rollback()
                raise

    def reconcile_legacy_exposure(
        self,
        cycle_id: str,
        *,
        operator_id: str,
        reconciled_additional_micro_usd: int,
        reason: str,
        evidence_ref: Optional[str] = None,
    ) -> ResearchBudgetCycle:
        """
        Explicitly reconcile unbounded legacy exposure after authenticated operator review.
        Requires either a positive conservative bound (>0 micro-USD) or an explicit
        billing evidence_ref proving zero provider charge (no arbitrary zero-cost settlement).
        Records an immutable audit row in research_budget_authorizations.
        """
        if not operator_id or not operator_id.strip():
            raise ValueError("Authenticated operator_id is required to reconcile legacy exposure.")
        if not reason or not reason.strip():
            raise ValueError("Explicit audit reason is required to reconcile legacy exposure.")
        if isinstance(reconciled_additional_micro_usd, bool) or int(reconciled_additional_micro_usd) < 0:
            raise ValueError("reconciled_additional_micro_usd must be a non-negative integer.")
        add_micro = int(reconciled_additional_micro_usd)
        clean_evidence = (evidence_ref or "").strip()
        if add_micro == 0:
            ev_lower = clean_evidence.lower()
            valid_prefixes = (
                "gcp-billing",
                "billing-export",
                "invoice:",
                "invoice-",
                "provider-statement",
                "receipt:",
                "receipt-",
                "audit-ref:",
            )
            if (
                not clean_evidence
                or len(clean_evidence) < 10
                or not any(ev_lower.startswith(p) for p in valid_prefixes)
            ):
                raise ValueError(
                    "Arbitrary zero-cost legacy settlement is prohibited: provide either a positive "
                    "conservative bound (>0 micro-USD) or a verified billing evidence_ref "
                    "(e.g. 'gcp-billing-...', 'invoice:...', 'billing-export-...')."
                )

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                if not existing:
                    raise ValueError(f"Cycle not found: {cycle_id}")
                if existing["status"] != "ACTIVE":
                    raise ValueError(
                        f"Cannot reconcile non-active cycle '{cycle_id}' (status={existing['status']})."
                    )
                if not existing["legacy_has_unbounded_exposure"]:
                    raise ValueError(
                        f"Cycle '{cycle_id}' does not have an active LEGACY_UNBOUNDED_EXPOSURE block."
                    )

                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE research_budget_cycles
                    SET legacy_confirmed_micro_usd = legacy_confirmed_micro_usd + ?,
                        legacy_has_unbounded_exposure = 0,
                        updated_at = ?
                    WHERE cycle_id = ?;
                    """,
                    (add_micro, now_iso, cycle_id),
                )
                audit_reason = (
                    f"LEGACY_EXPOSURE_RECONCILED (+{add_micro} micro-USD"
                    + (f", evidence={clean_evidence}" if clean_evidence else ", conservative_bound")
                    + f"): {reason.strip()}"
                )
                conn.execute(
                    """
                    INSERT INTO research_budget_authorizations (
                        auth_event_id, cycle_id, candidate_id,
                        previous_level, new_level,
                        previous_cap_micro_usd, new_cap_micro_usd,
                        operator_id, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        f"bauth_{uuid.uuid4().hex[:12]}",
                        cycle_id,
                        existing["candidate_id"],
                        existing["budget_level"],
                        existing["budget_level"],
                        int(existing["authorized_cap_micro_usd"]),
                        int(existing["authorized_cap_micro_usd"]),
                        operator_id.strip(),
                        audit_reason,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                conn.commit()
                return _row_to_cycle(row)
            except Exception:
                conn.rollback()
                raise

    def _compute_cycle_status_in_tx(
        self,
        conn: sqlite3.Connection,
        cycle: ResearchBudgetCycle,
        *,
        stricter_cap_micro_usd: Optional[int] = None,
        estimated_next_attempt_micro_usd: int = 0,
        exhaustion_reason: Optional[str] = None,
        uncertain_replay_blocked_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        row_conf = conn.execute(
            """
            SELECT COALESCE(SUM(confirmed_micro_usd), 0)
            FROM research_attempt_reservations
            WHERE cycle_id = ? AND status = ?;
            """,
            (cycle.cycle_id, RESERVATION_CONFIRMED),
        ).fetchone()
        confirmed_attempts_micro = int(row_conf[0] or 0)

        row_unsettled = conn.execute(
            """
            SELECT COALESCE(SUM(estimated_max_micro_usd), 0)
            FROM research_attempt_reservations
            WHERE cycle_id = ? AND status IN (?, ?);
            """,
            (cycle.cycle_id, RESERVATION_RESERVED, RESERVATION_UNCERTAIN_USAGE),
        ).fetchone()
        unsettled_micro = int(row_unsettled[0] or 0)

        total_confirmed_micro = cycle.legacy_confirmed_micro_usd + confirmed_attempts_micro
        effective_ceiling_micro = cycle.authorized_cap_micro_usd
        if stricter_cap_micro_usd is not None:
            effective_ceiling_micro = min(effective_ceiling_micro, int(stricter_cap_micro_usd))

        available_micro = max(0, effective_ceiling_micro - total_confirmed_micro - unsettled_micro)
        legacy_block_reason = (
            "LEGACY_UNBOUNDED_EXPOSURE: Historical research attempts contain unknown or "
            "unbounded provider billing; explicit operator reconciliation is required before "
            "additional paid execution."
            if cycle.legacy_has_unbounded_exposure
            else None
        )
        return {
            "cycle_id": cycle.cycle_id,
            "candidate_id": cycle.candidate_id,
            "budget_level": cycle.budget_level,
            "authorized_cap_micro_usd": effective_ceiling_micro,
            "authorized_cap_usd": micro_to_usd(effective_ceiling_micro),
            "cycle_cap_micro_usd": cycle.authorized_cap_micro_usd,
            "cycle_cap_usd": micro_to_usd(cycle.authorized_cap_micro_usd),
            "confirmed_cost_micro_usd": total_confirmed_micro,
            "confirmed_cost_usd": micro_to_usd(total_confirmed_micro),
            "unsettled_potential_micro_usd": unsettled_micro,
            "unsettled_potential_usd": micro_to_usd(unsettled_micro),
            "available_budget_micro_usd": available_micro,
            "available_budget_usd": micro_to_usd(available_micro),
            "estimated_next_attempt_micro_usd": int(estimated_next_attempt_micro_usd),
            "estimated_next_attempt_usd": micro_to_usd(estimated_next_attempt_micro_usd),
            "next_eligible_budget_tier": next_eligible_budget_level(cycle.budget_level),
            "budget_exhaustion_reason": exhaustion_reason,
            "uncertain_replay_blocked_reason": uncertain_replay_blocked_reason,
            "legacy_has_unbounded_exposure": cycle.legacy_has_unbounded_exposure,
            "legacy_exposure_block_reason": legacy_block_reason,
        }

    def get_cycle_status(
        self,
        cycle_id: str,
        *,
        stricter_cap_micro_usd: Optional[int] = None,
        estimated_next_attempt_micro_usd: int = 0,
    ) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                (cycle_id,),
            ).fetchone()
            if not row:
                raise ValueError(f"Research budget cycle not found: {cycle_id}")
            return self._compute_cycle_status_in_tx(
                conn,
                _row_to_cycle(row),
                stricter_cap_micro_usd=stricter_cap_micro_usd,
                estimated_next_attempt_micro_usd=estimated_next_attempt_micro_usd,
            )

    def _validate_and_consume_replay_approval_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        approval_id: str,
        nonce: str,
        cycle_id: Optional[str],
        candidate_id: str,
        uncertain_reservation_id: str,
        new_reservation_id: str,
        snapshot_id: Optional[str] = None,
        chunk_index: Optional[int] = None,
        chunk_hash: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        operator_id: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        Validate every binding of a single-use uncertain replay approval and atomically
        consume it inside an existing BEGIN IMMEDIATE transaction.
        """
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        row = conn.execute(
            """
            SELECT * FROM research_uncertain_replay_approvals
            WHERE approval_id = ? AND nonce = ?;
            """,
            (approval_id, nonce),
        ).fetchone()
        if not row:
            return False, "Uncertain replay approval not found or invalid nonce."
        if row["candidate_id"] != candidate_id:
            return False, "Uncertain replay approval candidate mismatch."
        if cycle_id is not None and row["cycle_id"] != cycle_id:
            return False, "Uncertain replay approval research cycle mismatch."
        if row["uncertain_reservation_id"] != uncertain_reservation_id:
            return False, "Uncertain replay approval is bound to a different uncertain attempt."
        if operator_id is not None and operator_id.strip() and row["operator_id"] != operator_id.strip():
            return False, "Uncertain replay approval operator identity mismatch."
        if row["consumed_at"] is not None:
            return False, "Uncertain replay approval has already been consumed."
        try:
            exp_dt = datetime.fromisoformat(row["expires_at"])
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return False, "Uncertain replay approval has malformed expiration timestamp."
        if exp_dt < now_dt:
            return False, "Uncertain replay approval has expired."

        orig = conn.execute(
            """
            SELECT * FROM research_attempt_reservations
            WHERE reservation_id = ?;
            """,
            (uncertain_reservation_id,),
        ).fetchone()
        if not orig:
            return False, "Bound original uncertain reservation not found."
        if orig["cycle_id"] != row["cycle_id"] or orig["candidate_id"] != candidate_id:
            return False, "Bound original uncertain reservation cycle/candidate mismatch."
        if orig["status"] not in (RESERVATION_UNCERTAIN_USAGE, RESERVATION_RESERVED):
            return False, f"Bound original reservation is no longer uncertain (status={orig['status']})."
        if int(row["disclosed_exposure_micro_usd"]) != int(orig["estimated_max_micro_usd"]):
            return False, "Uncertain replay approval disclosed financial exposure mismatch."
        if snapshot_id is not None and orig["snapshot_id"] != snapshot_id:
            return False, "Uncertain replay approval snapshot mismatch."
        if chunk_index is not None and int(orig["chunk_index"]) != int(chunk_index):
            return False, "Uncertain replay approval chunk index mismatch."
        if chunk_hash is not None and orig["chunk_hash"] != chunk_hash:
            return False, "Uncertain replay approval chunk hash mismatch."
        if provider is not None and orig["provider"].lower() != provider.lower():
            return False, "Uncertain replay approval provider mismatch."
        if model is not None and orig["model"].lower() != model.lower():
            return False, "Uncertain replay approval model mismatch."

        cur = conn.execute(
            """
            UPDATE research_uncertain_replay_approvals
            SET consumed_at = ?, consumed_by_reservation_id = ?
            WHERE approval_id = ? AND consumed_at IS NULL;
            """,
            (now_iso, new_reservation_id, approval_id),
        )
        if cur.rowcount != 1:
            return False, "Uncertain replay approval concurrently consumed."
        return True, "OK"

    def reserve_attempt(
        self,
        *,
        cycle_id: str,
        attempt_key: str,
        analysis_id: str,
        candidate_id: str,
        snapshot_id: str,
        chunk_index: int,
        chunk_hash: str,
        attempt_number: int,
        provider: str,
        model: str,
        estimated_max_micro_usd: int,
        authorization_ref: Optional[str] = None,
        global_reservation_id: Optional[str] = None,
        stricter_cap_micro_usd: Optional[int] = None,
        replay_of_reservation_id: Optional[str] = None,
        replay_approval_id: Optional[str] = None,
        replay_approval_nonce: Optional[str] = None,
        replay_approval_operator_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        """
        Atomically reserve estimated_max_micro_usd BEFORE HTTP dispatch.
        When replay_of_reservation_id is provided, atomically validates and consumes
        the bound single-use uncertain replay approval in the same BEGIN IMMEDIATE
        transaction so concurrent replays cannot race or orphan reservations.
        Enforces:
        confirmed_cost + unsettled_potential_exposure + next_attempt_reservation <= effective_ceiling.
        Returns (allowed, reservation_id, status_snapshot).
        """
        est_micro = max(0, int(estimated_max_micro_usd))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE cycle_id = ?;",
                    (cycle_id,),
                ).fetchone()
                if not row:
                    conn.rollback()
                    raise ValueError(f"Research budget cycle not found: {cycle_id}")
                cycle = _row_to_cycle(row)
                if cycle.status != "ACTIVE":
                    status = self._compute_cycle_status_in_tx(
                        conn,
                        cycle,
                        stricter_cap_micro_usd=stricter_cap_micro_usd,
                        estimated_next_attempt_micro_usd=est_micro,
                        exhaustion_reason="CYCLE_NOT_ACTIVE",
                    )
                    conn.commit()
                    return False, None, status

                if cycle.legacy_has_unbounded_exposure:
                    status = self._compute_cycle_status_in_tx(
                        conn,
                        cycle,
                        stricter_cap_micro_usd=stricter_cap_micro_usd,
                        estimated_next_attempt_micro_usd=est_micro,
                        exhaustion_reason="LEGACY_UNBOUNDED_EXPOSURE",
                    )
                    conn.commit()
                    return False, None, status

                # Duplicate attempt_key guard (prevents duplicate dispatch)
                existing_attempt = conn.execute(
                    "SELECT reservation_id FROM research_attempt_reservations WHERE attempt_key = ?;",
                    (attempt_key,),
                ).fetchone()
                if existing_attempt:
                    status = self._compute_cycle_status_in_tx(
                        conn,
                        cycle,
                        stricter_cap_micro_usd=stricter_cap_micro_usd,
                        estimated_next_attempt_micro_usd=est_micro,
                        exhaustion_reason="DUPLICATE_ATTEMPT_KEY",
                    )
                    conn.commit()
                    return False, None, status

                pre_status = self._compute_cycle_status_in_tx(
                    conn,
                    cycle,
                    stricter_cap_micro_usd=stricter_cap_micro_usd,
                    estimated_next_attempt_micro_usd=est_micro,
                )
                projected_micro = (
                    pre_status["confirmed_cost_micro_usd"]
                    + pre_status["unsettled_potential_micro_usd"]
                    + est_micro
                )
                if projected_micro > pre_status["authorized_cap_micro_usd"]:
                    pre_status["budget_exhaustion_reason"] = "RESEARCH_BUDGET_EXHAUSTED"
                    conn.commit()
                    return False, None, pre_status

                reservation_id = f"res_{uuid.uuid4().hex[:14]}"

                # Atomic single-use replay approval consumption (when replaying an uncertain attempt)
                if replay_of_reservation_id is not None:
                    if not replay_approval_id or not replay_approval_nonce:
                        pre_status["uncertain_replay_blocked_reason"] = (
                            "Explicit single-use replay approval_id and nonce are required."
                        )
                        pre_status["budget_exhaustion_reason"] = "UNCERTAIN_REPLAY_NOT_APPROVED"
                        conn.commit()
                        return False, None, pre_status
                    appr_ok, appr_msg = self._validate_and_consume_replay_approval_in_tx(
                        conn,
                        approval_id=replay_approval_id,
                        nonce=replay_approval_nonce,
                        cycle_id=cycle_id,
                        candidate_id=candidate_id,
                        uncertain_reservation_id=replay_of_reservation_id,
                        new_reservation_id=reservation_id,
                        snapshot_id=snapshot_id,
                        chunk_index=chunk_index,
                        chunk_hash=chunk_hash,
                        provider=provider,
                        model=model,
                        operator_id=replay_approval_operator_id,
                    )
                    if not appr_ok:
                        pre_status["uncertain_replay_blocked_reason"] = appr_msg
                        pre_status["budget_exhaustion_reason"] = "UNCERTAIN_REPLAY_NOT_APPROVED"
                        conn.rollback()
                        return False, None, pre_status

                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO research_attempt_reservations (
                        reservation_id, attempt_key, cycle_id, analysis_id,
                        candidate_id, snapshot_id, chunk_index, chunk_hash,
                        attempt_number, provider, model, authorization_ref,
                        global_reservation_id, estimated_max_micro_usd,
                        confirmed_micro_usd, confirmed_input_tokens,
                        confirmed_output_tokens, status, usage_certainty,
                        outcome_reason, replay_of_reservation_id,
                        replay_approval_id, created_at, settled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 'reserved', NULL, ?, ?, ?, NULL);
                    """,
                    (
                        reservation_id,
                        attempt_key,
                        cycle_id,
                        analysis_id,
                        candidate_id,
                        snapshot_id,
                        int(chunk_index),
                        chunk_hash,
                        int(attempt_number),
                        provider,
                        model,
                        authorization_ref,
                        global_reservation_id,
                        est_micro,
                        RESERVATION_RESERVED,
                        replay_of_reservation_id,
                        replay_approval_id,
                        now_iso,
                    ),
                )
                post_status = self._compute_cycle_status_in_tx(
                    conn,
                    cycle,
                    stricter_cap_micro_usd=stricter_cap_micro_usd,
                    estimated_next_attempt_micro_usd=0,
                )
                conn.commit()
                return True, reservation_id, post_status
            except Exception:
                conn.rollback()
                raise

    def settle_confirmed(
        self,
        reservation_id: str,
        *,
        confirmed_micro_usd: int,
        input_tokens: int,
        output_tokens: int,
        outcome_reason: str = "HTTP_200_CONFIRMED",
    ) -> bool:
        """
        Atomically settle a RESERVED attempt as CONFIRMED exactly once.
        Returns True if settled, False if already settled (prevents double counting).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE research_attempt_reservations
                    SET status = ?,
                        usage_certainty = 'confirmed',
                        confirmed_micro_usd = ?,
                        confirmed_input_tokens = ?,
                        confirmed_output_tokens = ?,
                        outcome_reason = ?,
                        settled_at = ?
                    WHERE reservation_id = ? AND status = ?;
                    """,
                    (
                        RESERVATION_CONFIRMED,
                        max(0, int(confirmed_micro_usd)),
                        max(0, int(input_tokens)),
                        max(0, int(output_tokens)),
                        outcome_reason,
                        now_iso,
                        reservation_id,
                        RESERVATION_RESERVED,
                    ),
                )
                conn.commit()
                return cur.rowcount == 1
            except Exception:
                conn.rollback()
                raise

    def settle_released(self, reservation_id: str, *, outcome_reason: str) -> bool:
        """
        Release a RESERVED attempt ONLY when non-chargeable outcome is established
        (e.g., pre-dispatch abort, ConnectTimeout, ConnectError, HTTP 401/403/400).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE research_attempt_reservations
                    SET status = ?,
                        usage_certainty = 'released_no_charge',
                        confirmed_micro_usd = 0,
                        outcome_reason = ?,
                        settled_at = ?
                    WHERE reservation_id = ? AND status = ?;
                    """,
                    (
                        RESERVATION_RELEASED,
                        outcome_reason,
                        now_iso,
                        reservation_id,
                        RESERVATION_RESERVED,
                    ),
                )
                conn.commit()
                return cur.rowcount == 1
            except Exception:
                conn.rollback()
                raise

    def settle_uncertain(self, reservation_id: str, *, outcome_reason: str) -> bool:
        """
        Mark a RESERVED attempt as UNCERTAIN_USAGE, retaining estimated_max_micro_usd
        in unsettled exposure (never zero cost, never released by restart/timeout/cooldown).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE research_attempt_reservations
                    SET status = ?,
                        usage_certainty = 'unknown',
                        confirmed_micro_usd = NULL,
                        outcome_reason = ?,
                        settled_at = ?
                    WHERE reservation_id = ? AND status = ?;
                    """,
                    (
                        RESERVATION_UNCERTAIN_USAGE,
                        outcome_reason,
                        now_iso,
                        reservation_id,
                        RESERVATION_RESERVED,
                    ),
                )
                conn.commit()
                return cur.rowcount == 1
            except Exception:
                conn.rollback()
                raise

    def get_latest_uncertain_reservation(
        self,
        *,
        candidate_id: str,
        snapshot_id: str,
        chunk_index: int,
        chunk_hash: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Return the latest ambiguous-execution UNCERTAIN_USAGE or stale RESERVED
        attempt for a chunk, if any. Confirmed transient HTTP 503 failures retain
        their UNCERTAIN_USAGE financial reservation without blocking normal Resume.
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM research_attempt_reservations
                WHERE candidate_id = ? AND snapshot_id = ?
                  AND chunk_index = ? AND chunk_hash = ?
                  AND status IN (?, ?)
                  AND COALESCE(outcome_reason, '') != 'TRANSIENT_PROVIDER_UNAVAILABLE'
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (candidate_id, snapshot_id, int(chunk_index), chunk_hash, RESERVATION_UNCERTAIN_USAGE, RESERVATION_RESERVED),
            ).fetchone()
            return dict(row) if row else None

    def create_uncertain_replay_approval(
        self,
        *,
        cycle_id: str,
        candidate_id: str,
        uncertain_reservation_id: str,
        operator_id: str,
        reason: str,
        ttl_seconds: int = 900,
    ) -> Dict[str, Any]:
        """
        Create an explicit, authenticated, single-use replay approval bound to
        one exact uncertain attempt, its cycle/candidate/snapshot/chunk/provider/model,
        operator identity, and disclosed potential financial exposure.
        """
        if not operator_id or not operator_id.strip():
            raise ValueError("Authenticated operator_id is required for uncertain replay approval.")
        if not reason or not reason.strip():
            raise ValueError("Explicit reason is required for uncertain replay approval.")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cyc = conn.execute(
                    "SELECT status FROM research_budget_cycles WHERE cycle_id = ? AND candidate_id = ?;",
                    (cycle_id, candidate_id),
                ).fetchone()
                if not cyc or cyc["status"] != "ACTIVE":
                    raise ValueError(f"Active research budget cycle not found: {cycle_id}")
                res = conn.execute(
                    """
                    SELECT * FROM research_attempt_reservations
                    WHERE reservation_id = ? AND cycle_id = ? AND candidate_id = ?;
                    """,
                    (uncertain_reservation_id, cycle_id, candidate_id),
                ).fetchone()
                if not res:
                    raise ValueError(f"Uncertain reservation not found: {uncertain_reservation_id}")
                if res["status"] not in (RESERVATION_UNCERTAIN_USAGE, RESERVATION_RESERVED):
                    raise ValueError(
                        f"Reservation '{uncertain_reservation_id}' is not uncertain (status={res['status']})."
                    )

                now = datetime.now(timezone.utc)
                now_iso = now.isoformat()
                exp_iso = (now + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()
                approval_id = f"rply_{uuid.uuid4().hex[:12]}"
                nonce = uuid.uuid4().hex
                exposure_micro = int(res["estimated_max_micro_usd"])

                conn.execute(
                    """
                    INSERT INTO research_uncertain_replay_approvals (
                        approval_id, cycle_id, candidate_id, uncertain_reservation_id,
                        disclosed_exposure_micro_usd, operator_id, reason,
                        nonce, expires_at, consumed_at, consumed_by_reservation_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?);
                    """,
                    (
                        approval_id,
                        cycle_id,
                        candidate_id,
                        uncertain_reservation_id,
                        exposure_micro,
                        operator_id.strip(),
                        reason.strip(),
                        nonce,
                        exp_iso,
                        now_iso,
                    ),
                )
                conn.commit()
                return {
                    "approval_id": approval_id,
                    "cycle_id": cycle_id,
                    "candidate_id": candidate_id,
                    "snapshot_id": res["snapshot_id"],
                    "chunk_index": int(res["chunk_index"]),
                    "chunk_hash": res["chunk_hash"],
                    "attempt_number": int(res["attempt_number"]),
                    "provider": res["provider"],
                    "model": res["model"],
                    "uncertain_reservation_id": uncertain_reservation_id,
                    "disclosed_exposure_micro_usd": exposure_micro,
                    "disclosed_exposure_usd": micro_to_usd(exposure_micro),
                    "operator_id": operator_id.strip(),
                    "reason": reason.strip(),
                    "nonce": nonce,
                    "expires_at": exp_iso,
                }
            except Exception:
                conn.rollback()
                raise

    def consume_uncertain_replay_approval(
        self,
        *,
        approval_id: str,
        nonce: str,
        candidate_id: str,
        uncertain_reservation_id: str,
        new_reservation_id: str,
        cycle_id: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        chunk_index: Optional[int] = None,
        chunk_hash: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        operator_id: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Atomically validate all bindings and consume a single-use uncertain replay approval."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                ok, msg = self._validate_and_consume_replay_approval_in_tx(
                    conn,
                    approval_id=approval_id,
                    nonce=nonce,
                    cycle_id=cycle_id,
                    candidate_id=candidate_id,
                    uncertain_reservation_id=uncertain_reservation_id,
                    new_reservation_id=new_reservation_id,
                    snapshot_id=snapshot_id,
                    chunk_index=chunk_index,
                    chunk_hash=chunk_hash,
                    provider=provider,
                    model=model,
                    operator_id=operator_id,
                )
                if ok:
                    conn.commit()
                else:
                    conn.rollback()
                return ok, msg
            except Exception:
                conn.rollback()
                raise

    def list_legacy_unbounded_attempts(self, candidate_id: str) -> List[Dict[str, Any]]:
        """Read-only list of historical analysis_chunk_attempts causing LEGACY_UNBOUNDED_EXPOSURE."""
        with self._connect() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='analysis_chunk_attempts';"
            ).fetchone()
            if not tbl:
                return []
            rows = conn.execute(
                """
                SELECT attempt_id, analysis_id, snapshot_id, chunk_index, provider, model,
                       status, input_tokens, output_tokens, cost_estimate, created_at, error_message
                FROM analysis_chunk_attempts
                WHERE candidate_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                st = (r["status"] or "").upper()
                cost_est = r["cost_estimate"]
                err_msg = str(r["error_message"] or "").upper()
                is_unbounded = False
                if st == "UNCERTAIN_TIMEOUT":
                    is_unbounded = True
                elif st in ("COMPLETED", "TRUNCATED", "SCHEMA_INVALID"):
                    if cost_est is None or float(cost_est) < 0.0:
                        is_unbounded = True
                elif st == "FAILED":
                    if cost_est is None and not any(m in err_msg for m in _PROVEN_NON_CHARGEABLE_LEGACY_MARKERS):
                        if not (r["input_tokens"] == 0 and r["output_tokens"] == 0 and "PRE_DISPATCH" in err_msg):
                            is_unbounded = True
                elif cost_est is None or float(cost_est) < 0.0:
                    is_unbounded = True
                if is_unbounded:
                    out.append(dict(r))
            return out

    def get_operator_budget_view(
        self,
        candidate_id: str,
        *,
        snapshot_id: Optional[str] = None,
        provider: str = "gemini",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        estimated_next_attempt_micro_usd: int = 0,
        stricter_cap_micro_usd: Optional[int] = None,
        cooldown_registry: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Read-only structured state contract for PHASE-02R-02G Operator Budget UI.
        Returns cycle identity, tier, ceiling, confirmed cost, unsettled exposure,
        available budget, next-attempt estimate, next eligible tier, exhaustion/legacy
        block reasons, cooldown status, legacy unbounded records, and uncertain replay
        approval state without mutating database, running migrations, or mutating probe state.
        """
        from sales_engine.llm_gateway.gemini_reliability import (
            GLOBAL_GEMINI_COOLDOWN,
            build_cooldown_scope_key,
        )
        from sales_engine.research.pricing_config import DEFAULT_GEMINI_MODEL

        eff_model = model or (DEFAULT_GEMINI_MODEL if provider.lower() == "gemini" else "default")
        cd_info = {
            "cooldown_active": False,
            "next_eligible_retry_utc": None,
            "cooldown_reason": None,
        }
        if provider.lower() == "gemini":
            reg = cooldown_registry or GLOBAL_GEMINI_COOLDOWN
            key_val = api_key or ""
            if key_val:
                scope_key = build_cooldown_scope_key(provider.lower(), eff_model, key_val)
                st_cd = reg.get_status(scope_key)
                cd_info = {
                    "cooldown_active": bool(st_cd["cooldown_active"]),
                    "next_eligible_retry_utc": st_cd["next_eligible_retry_utc"],
                    "cooldown_reason": st_cd["reason"] or None,
                }

        with self._connect() as conn:
            has_cycles_tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='research_budget_cycles';"
            ).fetchone()
            row = (
                conn.execute(
                    """
                    SELECT * FROM research_budget_cycles
                    WHERE candidate_id = ? AND status = 'ACTIVE'
                    LIMIT 1;
                    """,
                    (candidate_id,),
                ).fetchone()
                if has_cycles_tbl
                else None
            )
            if not row:
                has_legacy, legacy_conf, legacy_unb = _compute_legacy_exposure(conn, candidate_id)
                eff_cap = BUDGET_LEVELS_MICRO_USD[DEFAULT_BUDGET_LEVEL]
                if stricter_cap_micro_usd is not None:
                    eff_cap = min(eff_cap, int(stricter_cap_micro_usd))
                avail = max(0, eff_cap - legacy_conf)
                exh = "LEGACY_UNBOUNDED_EXPOSURE" if legacy_unb else (
                    "RESEARCH_BUDGET_EXHAUSTED"
                    if estimated_next_attempt_micro_usd > 0 and legacy_conf + estimated_next_attempt_micro_usd > eff_cap
                    else None
                )
                active_pol = self.get_active_budget_policy()
                presets_sorted = sorted(
                    ((k, int(v)) for k, v in (active_pol.get("presets_micro_usd") or BUDGET_LEVELS_MICRO_USD).items()),
                    key=lambda kv: kv[1],
                )
                return {
                    "cycle_id": None,
                    "candidate_id": candidate_id,
                    "budget_level": DEFAULT_BUDGET_LEVEL,
                    "authorized_cap_micro_usd": eff_cap,
                    "authorized_cap_usd": micro_to_usd(eff_cap),
                    "confirmed_cost_micro_usd": legacy_conf,
                    "confirmed_cost_usd": micro_to_usd(legacy_conf),
                    "active_reserved_micro_usd": 0,
                    "active_reserved_usd": 0.0,
                    "historical_uncertain_micro_usd": 0,
                    "historical_uncertain_usd": 0.0,
                    "unsettled_potential_micro_usd": 0,
                    "unsettled_potential_usd": 0.0,
                    "available_budget_micro_usd": avail,
                    "available_budget_usd": micro_to_usd(avail),
                    "estimated_next_attempt_micro_usd": int(estimated_next_attempt_micro_usd),
                    "estimated_next_attempt_usd": micro_to_usd(estimated_next_attempt_micro_usd),
                    "next_eligible_budget_tier": next_eligible_budget_level(DEFAULT_BUDGET_LEVEL),
                    "budget_exhaustion_reason": exh,
                    "cooldown_active": cd_info["cooldown_active"],
                    "next_eligible_retry_utc": cd_info["next_eligible_retry_utc"],
                    "cooldown_reason": cd_info["cooldown_reason"],
                    "legacy_adopted": has_legacy,
                    "legacy_has_unbounded_exposure": legacy_unb,
                    "legacy_exposure_block_reason": (
                        "LEGACY_UNBOUNDED_EXPOSURE: Historical research attempts contain unknown or "
                        "unbounded provider billing; explicit operator reconciliation is required."
                        if legacy_unb
                        else None
                    ),
                    "legacy_unbounded_attempts": self.list_legacy_unbounded_attempts(candidate_id) if legacy_unb else [],
                    "uncertain_replay_state": {
                        "blocked": False,
                        "pending_uncertain_reservations": [],
                        "active_approvals": [],
                    },
                    "active_policy_version": active_pol.get("policy_version", LEGACY_POLICY_VERSION),
                    "allow_custom_authorization": bool(active_pol.get("allow_custom_authorization", True)),
                    "max_custom_cap_micro_usd": int(active_pol.get("max_custom_cap_micro_usd", DEFAULT_MAX_CUSTOM_CAP_MICRO_USD)),
                    "max_custom_cap_usd": micro_to_usd(int(active_pol.get("max_custom_cap_micro_usd", DEFAULT_MAX_CUSTOM_CAP_MICRO_USD))),
                    "active_policy_presets": [
                        {
                            "level": k,
                            "cap_micro_usd": v,
                            "cap_usd": micro_to_usd(v),
                            "eligible_upgrade": v > eff_cap,
                        }
                        for k, v in presets_sorted
                    ],
                }

            cycle = _row_to_cycle(row)
            status = self._compute_cycle_status_in_tx(
                conn,
                cycle,
                stricter_cap_micro_usd=stricter_cap_micro_usd,
                estimated_next_attempt_micro_usd=estimated_next_attempt_micro_usd,
            )
            if cycle.legacy_has_unbounded_exposure:
                status["budget_exhaustion_reason"] = "LEGACY_UNBOUNDED_EXPOSURE"
            elif (
                estimated_next_attempt_micro_usd > 0
                and status["confirmed_cost_micro_usd"]
                + status["unsettled_potential_micro_usd"]
                + int(estimated_next_attempt_micro_usd)
                > status["authorized_cap_micro_usd"]
            ):
                status["budget_exhaustion_reason"] = "RESEARCH_BUDGET_EXHAUSTED"

            q_unc = """
                SELECT reservation_id, snapshot_id, chunk_index, chunk_hash, attempt_number,
                       provider, model, estimated_max_micro_usd, status, outcome_reason, created_at
                FROM research_attempt_reservations
                WHERE cycle_id = ? AND status IN (?, ?)
                  AND COALESCE(outcome_reason, '') != 'TRANSIENT_PROVIDER_UNAVAILABLE'
            """
            params_unc: List[Any] = [cycle.cycle_id, RESERVATION_UNCERTAIN_USAGE, RESERVATION_RESERVED]
            if snapshot_id:
                q_unc += " AND snapshot_id = ?"
                params_unc.append(snapshot_id)
            q_unc += " ORDER BY created_at DESC;"
            unc_rows = [dict(r) for r in conn.execute(q_unc, tuple(params_unc)).fetchall()]

            now_iso = datetime.now(timezone.utc).isoformat()
            appr_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT approval_id, uncertain_reservation_id, disclosed_exposure_micro_usd,
                           operator_id, reason, nonce, expires_at, created_at
                    FROM research_uncertain_replay_approvals
                    WHERE cycle_id = ? AND consumed_at IS NULL AND expires_at >= ?
                    ORDER BY created_at DESC;
                    """,
                    (cycle.cycle_id, now_iso),
                ).fetchall()
            ]
            status.update(cd_info)
            status["legacy_adopted"] = cycle.legacy_adopted
            status["legacy_unbounded_attempts"] = (
                self.list_legacy_unbounded_attempts(candidate_id)
                if cycle.legacy_has_unbounded_exposure
                else []
            )
            status["uncertain_replay_state"] = {
                "blocked": bool(unc_rows),
                "pending_uncertain_reservations": unc_rows,
                "active_approvals": appr_rows,
            }
            # STAB-05C-FIN: Separate active reserved vs historical uncertain + attach versioned policy metadata
            res_bd = conn.execute(
                """
                SELECT status, COALESCE(SUM(estimated_max_micro_usd), 0) AS s
                FROM research_attempt_reservations
                WHERE cycle_id = ? AND status IN ('RESERVED', 'UNCERTAIN_USAGE')
                GROUP BY status;
                """,
                (cycle.cycle_id,),
            ).fetchall()
            bd_map = {r["status"]: int(r["s"] or 0) for r in res_bd}
            active_res_m = bd_map.get(RESERVATION_RESERVED, 0)
            hist_unc_m = bd_map.get(RESERVATION_UNCERTAIN_USAGE, 0)
            active_pol = self.get_active_budget_policy()
            presets_sorted = sorted(
                ((k, int(v)) for k, v in (active_pol.get("presets_micro_usd") or BUDGET_LEVELS_MICRO_USD).items()),
                key=lambda kv: kv[1],
            )
            cur_cap_m = int(status.get("authorized_cap_micro_usd") or 0)
            status["active_reserved_micro_usd"] = active_res_m
            status["active_reserved_usd"] = micro_to_usd(active_res_m)
            status["historical_uncertain_micro_usd"] = hist_unc_m
            status["historical_uncertain_usd"] = micro_to_usd(hist_unc_m)
            status["active_policy_version"] = active_pol.get("policy_version", LEGACY_POLICY_VERSION)
            status["allow_custom_authorization"] = bool(active_pol.get("allow_custom_authorization", True))
            status["max_custom_cap_micro_usd"] = int(active_pol.get("max_custom_cap_micro_usd", DEFAULT_MAX_CUSTOM_CAP_MICRO_USD))
            status["max_custom_cap_usd"] = micro_to_usd(status["max_custom_cap_micro_usd"])
            status["active_policy_presets"] = [
                {
                    "level": k,
                    "cap_micro_usd": v,
                    "cap_usd": micro_to_usd(v),
                    "eligible_upgrade": v > cur_cap_m,
                }
                for k, v in presets_sorted
            ]
            return status

    def consume_auth_nonce(
        self,
        nonce: str,
        *,
        operation: str,
        cycle_id: Optional[str] = None,
        candidate_id: Optional[str] = None,
        operator_id: Optional[str] = None,
        approved_cap_micro_usd: Optional[int] = None,
    ) -> bool:
        """
        Atomically consume an authorization nonce in SQLite.
        Returns True on first consumption, False if already consumed (replay).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO consumed_auth_nonces (
                        nonce, cycle_id, candidate_id, operation,
                        operator_id, approved_cap_micro_usd, consumed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        nonce,
                        cycle_id,
                        candidate_id,
                        operation,
                        operator_id,
                        approved_cap_micro_usd,
                        now_iso,
                    ),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                conn.rollback()
                return False
            except Exception:
                conn.rollback()
                raise

    def list_budget_authorizations(self, cycle_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM research_budget_authorizations
                WHERE cycle_id = ?
                ORDER BY created_at ASC;
                """,
                (cycle_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_attempt_reservations(self, cycle_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM research_attempt_reservations
                WHERE cycle_id = ?
                ORDER BY created_at ASC;
                """,
                (cycle_id,),
            ).fetchall()
            return [dict(r) for r in rows]
