"""
sales_engine/discovery_v2/hybrid_discovery.py
PHASE-02F-02 / PHASE-02F-03B-01: Hybrid & AI-Assisted Discovery Runtime & Financial Safety.

Invariants:
- Requires explicit Discovery-scoped spending authorization (DiscoveryBudgetStore) for
  AI_ASSISTED / HYBRID execution; never invents a default spending cap.
- Never consumes company Research budget cycles (research_budget_cycles).
- Enforces every-attempt atomic reservation before dispatch:
    1. ProviderQuotaStore.reserve_quota_slot()
    2. BudgetLedger.reserve() (global $1.00/day, $15.00/mo, $0.10/req)
    3. DiscoveryBudgetStore.reserve_attempt() (BEGIN IMMEDIATE)
  with fail-closed rollback on partial failure and zero open DB transactions during HTTP.
- Preserves CONFIRMED, RELEASED, and UNCERTAIN_USAGE settlement semantics across restarts.
- Never treats HTTP 503 or missing usage metadata as zero usage.
- Actual billed cost remains UNKNOWN without explicit provider billing evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.contracts import ModelTier
from sales_engine.llm_gateway.interface import LLMRequest, LLMResponse
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.six_provider_registry import (
    SIX_PROVIDER_SPECS,
    build_six_provider_gateway,
    validate_provider_model_admission,
)
from sales_engine.research.pricing_config import (
    calculate_cost,
    get_strict_model_pricing,
)
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceRecord,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile


VALID_ASSESSMENT_MODES = ("LOCAL", "AI_ASSISTED", "HYBRID")
HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS = 600

HYBRID_DISCOVERY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "recommended_fit_band": {"type": "string"},
        "relationship_hypothesis": {"type": "string"},
        "discipline_summary": {"type": "string"},
        "confidence": {"type": "number"},
        "reasoning": {"type": "string"},
        "missing_evidence_note": {"type": "string"},
    },
    "required": [
        "recommended_fit_band",
        "relationship_hypothesis",
        "discipline_summary",
        "confidence",
        "reasoning",
        "missing_evidence_note",
    ],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class DiscoveryAuthorization:
    auth_id: str
    run_id: str
    operator_id: str
    provider_id: str
    model_id: str
    transport: str
    assessment_mode: str
    config_fingerprint: str
    max_authorized_micro_usd: int
    status: str
    created_at: str
    expires_at: Optional[str] = None


class DiscoveryBudgetStore:
    """
    Durable, atomic (BEGIN IMMEDIATE) Discovery-scoped spending authorization and
    per-attempt reservation store. Strictly isolated from research_budget_cycles.
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS discovery_ai_authorizations (
                    auth_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    operator_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    transport TEXT NOT NULL,
                    assessment_mode TEXT NOT NULL,
                    config_fingerprint TEXT NOT NULL,
                    max_authorized_micro_usd INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    created_at TEXT NOT NULL,
                    expires_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_disc_auth_run ON discovery_ai_authorizations(run_id, status);

                CREATE TABLE IF NOT EXISTS discovery_ai_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    attempt_key TEXT NOT NULL UNIQUE,
                    auth_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    provider_id TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    estimated_max_micro_usd INTEGER NOT NULL,
                    confirmed_micro_usd INTEGER,
                    confirmed_input_tokens INTEGER,
                    confirmed_output_tokens INTEGER,
                    global_reservation_id TEXT,
                    quota_event_id TEXT,
                    status TEXT NOT NULL,
                    usage_certainty TEXT NOT NULL,
                    outcome_reason TEXT,
                    created_at TEXT NOT NULL,
                    settled_at TEXT,
                    FOREIGN KEY (auth_id) REFERENCES discovery_ai_authorizations(auth_id)
                );
                CREATE INDEX IF NOT EXISTS idx_disc_res_auth ON discovery_ai_reservations(auth_id, status);
                """
            )

    def create_authorization(
        self,
        *,
        run_id: str,
        operator_id: str,
        provider_id: str,
        model_id: str,
        transport: str,
        assessment_mode: str,
        max_authorized_micro_usd: int,
        config_fingerprint: str = "",
        expires_at: Optional[str] = None,
        auth_id: Optional[str] = None,
    ) -> DiscoveryAuthorization:
        if max_authorized_micro_usd <= 0:
            raise ValueError("max_authorized_micro_usd must be positive.")
        if not operator_id or not operator_id.strip():
            raise ValueError("operator_id is required.")
        aid = auth_id or f"dauth_{uuid.uuid4().hex[:14]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        fp = config_fingerprint or hashlib.sha256(
            f"{run_id}:{provider_id}:{model_id}:{transport}:{assessment_mode}".encode("utf-8")
        ).hexdigest()[:16]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO discovery_ai_authorizations (
                        auth_id, run_id, operator_id, provider_id, model_id, transport,
                        assessment_mode, config_fingerprint, max_authorized_micro_usd,
                        status, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?);
                    """,
                    (
                        aid, run_id, operator_id.strip(), provider_id.lower(), model_id,
                        transport, assessment_mode.upper(), fp, int(max_authorized_micro_usd),
                        now_iso, expires_at,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return DiscoveryAuthorization(
            auth_id=aid, run_id=run_id, operator_id=operator_id.strip(),
            provider_id=provider_id.lower(), model_id=model_id, transport=transport,
            assessment_mode=assessment_mode.upper(), config_fingerprint=fp,
            max_authorized_micro_usd=int(max_authorized_micro_usd), status="ACTIVE",
            created_at=now_iso, expires_at=expires_at,
        )

    def get_authorization_status(self, auth_id: str) -> Optional[Dict[str, Any]]:
        if not auth_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_ai_authorizations WHERE auth_id = ?;",
                (auth_id,),
            ).fetchone()
            if not row:
                return None
            res_rows = conn.execute(
                "SELECT status, estimated_max_micro_usd, confirmed_micro_usd FROM discovery_ai_reservations WHERE auth_id = ?;",
                (auth_id,),
            ).fetchall()
        confirmed = sum(int(r["confirmed_micro_usd"] or 0) for r in res_rows if r["status"] == "CONFIRMED")
        reserved = sum(int(r["estimated_max_micro_usd"] or 0) for r in res_rows if r["status"] == "RESERVED")
        uncertain = sum(int(r["estimated_max_micro_usd"] or 0) for r in res_rows if r["status"] == "UNCERTAIN")
        committed = confirmed + reserved + uncertain
        max_cap = int(row["max_authorized_micro_usd"])
        expired = bool(row["expires_at"] and row["expires_at"] <= datetime.now(timezone.utc).isoformat())
        return {
            "auth_id": row["auth_id"],
            "run_id": row["run_id"],
            "operator_id": row["operator_id"],
            "provider_id": row["provider_id"],
            "model_id": row["model_id"],
            "transport": row["transport"],
            "assessment_mode": row["assessment_mode"],
            "config_fingerprint": row["config_fingerprint"],
            "max_authorized_micro_usd": max_cap,
            "confirmed_micro_usd": confirmed,
            "reserved_micro_usd": reserved,
            "uncertain_micro_usd": uncertain,
            "committed_micro_usd": committed,
            "available_micro_usd": max(0, max_cap - committed),
            "status": "EXPIRED" if expired else row["status"],
            "expired": expired,
        }

    def reserve_attempt(
        self,
        *,
        auth_id: str,
        attempt_key: str,
        run_id: str,
        candidate_id: str,
        attempt_number: int,
        provider_id: str,
        model_id: str,
        estimated_max_micro_usd: int,
        global_reservation_id: Optional[str] = None,
        quota_event_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT reservation_id, status FROM discovery_ai_reservations WHERE attempt_key = ?;",
                    (attempt_key,),
                ).fetchone()
                if existing:
                    conn.execute("ROLLBACK;")
                    return False, None, {"reason": "DUPLICATE_ATTEMPT_KEY", "existing_reservation_id": existing["reservation_id"]}

                auth = conn.execute(
                    "SELECT * FROM discovery_ai_authorizations WHERE auth_id = ?;",
                    (auth_id,),
                ).fetchone()
                if not auth:
                    conn.execute("ROLLBACK;")
                    return False, None, {"reason": "DISCOVERY_AUTH_MISSING"}
                if auth["status"] != "ACTIVE":
                    conn.execute("ROLLBACK;")
                    return False, None, {"reason": f"DISCOVERY_AUTH_{auth['status']}"}
                if auth["expires_at"] and auth["expires_at"] <= now_iso:
                    conn.execute("UPDATE discovery_ai_authorizations SET status = 'EXPIRED' WHERE auth_id = ?;", (auth_id,))
                    conn.execute("COMMIT;")
                    return False, None, {"reason": "DISCOVERY_AUTH_EXPIRED"}
                if auth["provider_id"] != provider_id.lower() or auth["model_id"] != model_id:
                    conn.execute("ROLLBACK;")
                    return False, None, {"reason": "DISCOVERY_AUTH_PROVIDER_MISMATCH"}

                rows = conn.execute(
                    "SELECT status, estimated_max_micro_usd, confirmed_micro_usd FROM discovery_ai_reservations WHERE auth_id = ?;",
                    (auth_id,),
                ).fetchall()
                committed = (
                    sum(int(r["confirmed_micro_usd"] or 0) for r in rows if r["status"] == "CONFIRMED")
                    + sum(int(r["estimated_max_micro_usd"] or 0) for r in rows if r["status"] in ("RESERVED", "UNCERTAIN"))
                )
                max_cap = int(auth["max_authorized_micro_usd"])
                if committed + int(estimated_max_micro_usd) > max_cap:
                    conn.execute("ROLLBACK;")
                    return False, None, {
                        "reason": "DISCOVERY_BUDGET_EXHAUSTED",
                        "committed_micro_usd": committed,
                        "estimated_max_micro_usd": estimated_max_micro_usd,
                        "max_authorized_micro_usd": max_cap,
                    }

                res_id = f"dres_{uuid.uuid4().hex[:14]}"
                conn.execute(
                    """
                    INSERT INTO discovery_ai_reservations (
                        reservation_id, attempt_key, auth_id, run_id, candidate_id,
                        attempt_number, provider_id, model_id, estimated_max_micro_usd,
                        global_reservation_id, quota_event_id, status, usage_certainty, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RESERVED', 'pending', ?);
                    """,
                    (
                        res_id, attempt_key, auth_id, run_id, candidate_id,
                        int(attempt_number), provider_id.lower(), model_id, int(estimated_max_micro_usd),
                        global_reservation_id, quota_event_id, now_iso,
                    ),
                )
                conn.execute("COMMIT;")
                return True, res_id, {"committed_micro_usd": committed + int(estimated_max_micro_usd), "max_authorized_micro_usd": max_cap}
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_reservation_status(self, reservation_id: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM discovery_ai_reservations WHERE reservation_id = ?;", (reservation_id,)).fetchone()
            return row["status"] if row else None

    def settle_confirmed(self, reservation_id: str, *, confirmed_micro_usd: int, input_tokens: int, output_tokens: int, outcome_reason: str = "HTTP_200_CONFIRMED") -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE discovery_ai_reservations
                SET status = 'CONFIRMED', usage_certainty = 'confirmed',
                    confirmed_micro_usd = ?, confirmed_input_tokens = ?, confirmed_output_tokens = ?,
                    outcome_reason = ?, settled_at = ?
                WHERE reservation_id = ? AND status = 'RESERVED';
                """,
                (int(confirmed_micro_usd), int(input_tokens), int(output_tokens), outcome_reason, now_iso, reservation_id),
            )
            conn.execute("COMMIT;")

    def settle_released(self, reservation_id: str, *, outcome_reason: str = "RELEASED_NO_CHARGE") -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE discovery_ai_reservations
                SET status = 'RELEASED', usage_certainty = 'released_no_charge',
                    confirmed_micro_usd = 0, outcome_reason = ?, settled_at = ?
                WHERE reservation_id = ? AND status = 'RESERVED';
                """,
                (outcome_reason, now_iso, reservation_id),
            )
            conn.execute("COMMIT;")

    def settle_uncertain(self, reservation_id: str, *, outcome_reason: str = "UNCERTAIN_USAGE") -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE discovery_ai_reservations
                SET status = 'UNCERTAIN', usage_certainty = 'unknown',
                    outcome_reason = ?, settled_at = ?
                WHERE reservation_id = ? AND status = 'RESERVED';
                """,
                (outcome_reason, now_iso, reservation_id),
            )
            conn.execute("COMMIT;")


def _build_discovery_model_candidate(provider_id: str, model_id: str) -> Optional[ModelCandidate]:
    pricing = get_strict_model_pricing(provider_id, model_id)
    if pricing is None or pricing.input_usd_per_1m is None or pricing.output_usd_per_1m is None:
        return None
    return ModelCandidate(
        candidate_id=f"discovery_{provider_id}_{model_id}"[:64],
        provider_id=provider_id,
        exact_model_id=model_id,
        tier=ModelTier.TIER_2_BALANCED,
        priority=1,
        enabled=True,
        allowed_tasks=["discovery_query_generation"],
        verified_capabilities={"structured_json": True},
        pricing=PricingMetadata(
            currency="USD",
            input_per_1m=pricing.input_usd_per_1m,
            output_per_1m=pricing.output_usd_per_1m,
            effective_date=pricing.source_date,
        ),
    )


def estimate_hybrid_discovery_preflight(
    *,
    provider_id: str,
    model_id: str,
    serialized_input_chars: int = 1200,
    max_output_tokens: int = HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
    db_path: Optional[str] = None,
    allow_mock_unverified: bool = False,
) -> Dict[str, Any]:
    """
    Read-only admission and cost preflight for AI_ASSISTED / HYBRID Discovery.
    Zero network calls, zero DB writes.
    """
    pid = (provider_id or "gemini").strip().lower()
    mid = (model_id or "").strip()

    ok_reg, reg_err, _ = validate_provider_model_admission(pid, mid)
    pricing = get_strict_model_pricing(pid, mid)

    acct_store = ProviderAccountStore(db_path=db_path) if db_path else None
    quota_store = ProviderQuotaStore(db_path=db_path) if db_path else None
    acct_cfg = acct_store.get_effective_config(pid) if acct_store else None

    if acct_cfg is not None:
        adm = evaluate_pre_dispatch_admission(
            provider_id=pid,
            model_id=mid,
            account_cfg=acct_cfg,
            serialized_input_chars=serialized_input_chars,
            max_output_tokens=max_output_tokens,
            requires_json_schema=True,
            quota_store=quota_store,
            allow_mock_unverified=allow_mock_unverified,
        )
        admitted = bool(adm.get("admitted"))
        reasons = [adm["reason"]] if adm.get("reason") else []
        pspec = SIX_PROVIDER_SPECS.get(pid)
        if not allow_mock_unverified and pspec and not (os.environ.get(pspec.env_var) or "").strip():
            admitted = False
            reasons.append(f"CREDENTIAL_MISSING: {pspec.env_var} is not set.")
        est_micro = adm.get("estimated_paid_equivalent_micro_usd") or adm.get("estimated_micro_usd")
    else:
        reasons = []
        if not ok_reg:
            reasons.append(reg_err)
        pspec = SIX_PROVIDER_SPECS.get(pid)
        if not allow_mock_unverified and pspec and not (os.environ.get(pspec.env_var) or "").strip():
            reasons.append(f"CREDENTIAL_MISSING: {pspec.env_var} is not set.")
        if pricing is None or pricing.input_usd_per_1m is None or pricing.output_usd_per_1m is None:
            reasons.append("PRICING_UNKNOWN: Model pricing must be verified before live dispatch.")
            est_micro = None
        else:
            est_micro = int(round(
                calculate_cost(
                    input_tokens=max(1, (serialized_input_chars + 3) // 4) + 200,
                    output_tokens=max_output_tokens,
                    provider=pid,
                    model=mid,
                ) * 1_000_000
            ))
        admitted = len(reasons) == 0

    return {
        "admitted": admitted,
        "blocking_reasons": reasons,
        "provider_id": pid,
        "model_id": mid,
        "estimated_max_micro_usd": est_micro,
        "estimated_max_usd": round(est_micro / 1_000_000.0, 6) if est_micro is not None else None,
        "pricing_version": pricing.pricing_version if pricing else "UNKNOWN",
    }


def assess_candidate_hybrid(
    *,
    assessment_mode: str,
    candidate_id: str,
    company_name: str,
    domain: str,
    observations: Sequence[Any],
    strategy: DiscoveryStrategyProfile,
    provider_id: str = "gemini",
    model_id: str = "gemini-3.5-flash-lite",
    db_path: Optional[str] = None,
    discovery_auth_id: Optional[str] = None,
    run_id: str = "disc_run_default",
    global_budget_ledger: Optional[BudgetLedger] = None,
    gateway_override: Optional[Any] = None,
    target_markets: Optional[Sequence[str]] = None,
    knowledge_context: Optional[Dict[str, Any]] = None,
    knowledge_session: Optional[Any] = None,
    allow_mock_unverified: bool = False,
) -> Tuple[StrategicEvidenceRecord, Dict[str, Any]]:
    """
    Evaluate a discovered candidate in LOCAL, AI_ASSISTED, or HYBRID mode.
    Enforces Discovery-scoped authorization + atomic Quota/Global/Discovery reservations
    before every physical HTTP attempt.
    """
    eff_mode = (assessment_mode or "LOCAL").strip().upper()
    if eff_mode not in VALID_ASSESSMENT_MODES:
        raise ValueError(f"Invalid assessment_mode '{assessment_mode}'.")

    ev_record = score_candidate_strategically(
        candidate_id=candidate_id,
        company_name=company_name,
        domain=domain,
        observations=observations,
        strategy=strategy,
        target_markets=target_markets,
        knowledge_context=knowledge_context,
        knowledge_session=knowledge_session,
    )

    if eff_mode == "LOCAL":
        return ev_record, {
            "assessment_mode": "LOCAL",
            "ai_status": "NOT_REQUESTED",
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": False,
        }

    # Build bounded prompt from observations
    obs_lines = []
    for o in list(observations)[:5]:
        obs_lines.append(
            f"- Title: {(getattr(o, 'title', '') or '')[:120]} | URL: {(getattr(o, 'url', '') or '')[:160]} | Snippet: {(getattr(o, 'snippet', '') or '')[:260]}"
        )
    obs_text = "\n".join(obs_lines) or "No search observations."
    sys_prompt = (
        "You are a B2B engineering discovery analyst for pyBIM. "
        "Return valid JSON only matching the schema. Never fabricate facts."
    )
    prompt = (
        f"Company: {company_name} ({domain})\n"
        f"Local deterministic score: {ev_record.strategic_fit_score} ({ev_record.fit_band})\n"
        f"Observations:\n{obs_text}\n"
        "Assess strategic BIM/engineering fit strictly from observed text. "
        "Do not invent missing facts or auto-exclude on missing evidence."
    )[:4000]

    preflight = estimate_hybrid_discovery_preflight(
        provider_id=provider_id,
        model_id=model_id,
        serialized_input_chars=len(prompt) + len(sys_prompt),
        max_output_tokens=HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
        db_path=db_path,
        allow_mock_unverified=allow_mock_unverified or (gateway_override is not None),
    )

    if not preflight["admitted"]:
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "BLOCKED_ADMISSION",
            "blocking_reasons": preflight["blocking_reasons"],
            "provider_id": preflight["provider_id"],
            "model_id": preflight["model_id"],
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    if not db_path or not discovery_auth_id:
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "BLOCKED_AUTHORIZATION",
            "blocking_reasons": ["DISCOVERY_AUTH_MISSING: Explicit Discovery spending authorization is required."],
            "provider_id": preflight["provider_id"],
            "model_id": preflight["model_id"],
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    pid = preflight["provider_id"]
    mid = preflight["model_id"]
    est_micro = int(preflight["estimated_max_micro_usd"] or 0)
    est_in_tok = max(1, (len(prompt) + len(sys_prompt) + 3) // 4) + 200

    disc_store = DiscoveryBudgetStore(db_path=db_path)
    acct_store = ProviderAccountStore(db_path=db_path)
    quota_store = ProviderQuotaStore(db_path=db_path)
    acct_cfg = acct_store.get_effective_config(pid)
    global_ledger = global_budget_ledger or BudgetLedger(
        db_path=str(Path(db_path).parent / "global_budget_ledger.db"),
        config=BudgetPolicyConfig(enabled=True),
    )
    global_cand = _build_discovery_model_candidate(pid, mid)

    linked_global: Dict[str, str] = {}
    linked_quota: Dict[str, str] = {}
    call_nonce = uuid.uuid4().hex[:8]

    def _reserve_attempt_cb(attempt_num: int) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        ok_q, err_q, q_ev_id = quota_store.reserve_quota_slot(
            provider_id=pid,
            model_id=mid,
            quota_cfg=acct_cfg.quota,
            projected_tokens=est_in_tok + HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
            require_known_limits=not (allow_mock_unverified or gateway_override is not None),
        )
        if not ok_q:
            return False, None, {"reason": "PROVIDER_QUOTA_EXHAUSTED", "quota_error": err_q}

        g_res_id: Optional[str] = None
        if global_cand is not None:
            try:
                g_req = LLMRequest(
                    request_id=f"disc_{hashlib.sha256(f'{run_id}:{candidate_id}:{call_nonce}:a{attempt_num}'.encode('utf-8')).hexdigest()[:24]}",
                    task_id="discovery_query_generation",
                    prompt=prompt,
                    system_prompt=sys_prompt,
                    provider=pid,
                    model=mid,
                    max_output_tokens=HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
                    timeout_seconds=30.0,
                )
                g_res = global_ledger.reserve(request=g_req, candidate=global_cand, declared_input_tokens=est_in_tok)
                g_res_id = g_res.reservation_id
            except Exception as g_exc:
                if q_ev_id:
                    quota_store.release_quota_slot(q_ev_id)
                return False, None, {"reason": f"GLOBAL_BUDGET_EXHAUSTED: {g_exc}", "global_error": str(g_exc)}

        ok_d, d_res_id, d_st = disc_store.reserve_attempt(
            auth_id=discovery_auth_id,
            attempt_key=f"{run_id}:{candidate_id}:{call_nonce}:a{attempt_num}",
            run_id=run_id,
            candidate_id=candidate_id,
            attempt_number=attempt_num,
            provider_id=pid,
            model_id=mid,
            estimated_max_micro_usd=est_micro,
            global_reservation_id=g_res_id,
            quota_event_id=q_ev_id,
        )
        if not ok_d or not d_res_id:
            if q_ev_id:
                quota_store.release_quota_slot(q_ev_id)
            if g_res_id:
                global_ledger.cancel_reservation(g_res_id, reason_code=str(d_st.get("reason") or "DISCOVERY_RESERVE_FAILED"))
            return False, None, d_st

        if g_res_id:
            linked_global[d_res_id] = g_res_id
        if q_ev_id:
            linked_quota[d_res_id] = q_ev_id
        return True, d_res_id, d_st

    def _settle_attempt_cb(res_id: str, outcome: str, details: Dict[str, Any]) -> None:
        g_res_id = linked_global.pop(res_id, None)
        q_ev_id = linked_quota.pop(res_id, None)
        if outcome == "CONFIRMED":
            raw_in = details.get("input_tokens")
            raw_out = details.get("output_tokens")
            if raw_in is None or raw_out is None:
                disc_store.settle_uncertain(res_id, outcome_reason=str(details.get("reason") or "HTTP_200_USAGE_MISSING"))
                if g_res_id:
                    global_ledger.mark_reservation_failed(g_res_id, error_code="HTTP_200_USAGE_MISSING", dispatched=True)
                return
            in_tok, out_tok = int(raw_in), int(raw_out)
            conf_micro = int(round(calculate_cost(input_tokens=in_tok, output_tokens=out_tok, provider=pid, model=mid) * 1_000_000))
            disc_store.settle_confirmed(res_id, confirmed_micro_usd=conf_micro, input_tokens=in_tok, output_tokens=out_tok)
            if q_ev_id:
                quota_store.settle_quota_slot(q_ev_id, actual_tokens=in_tok + out_tok, paid_equivalent_micro_usd=conf_micro)
            if g_res_id and global_cand is not None:
                global_ledger.reconcile_response(
                    reservation_id=g_res_id,
                    response=LLMResponse(content="{}", provider=pid, model=mid, task_id="discovery_hybrid_assessment", request_id=res_id, input_tokens=in_tok, output_tokens=out_tok),
                    candidate=global_cand,
                )
        elif outcome == "RELEASED":
            reason_str = str(details.get("reason") or "RELEASED_NO_CHARGE")
            disc_store.settle_released(res_id, outcome_reason=reason_str)
            if q_ev_id:
                quota_store.release_quota_slot(q_ev_id)
            if g_res_id:
                global_ledger.cancel_reservation(g_res_id, reason_code=reason_str)
        else:
            reason_str = str(details.get("reason") or "UNCERTAIN_USAGE")
            disc_store.settle_uncertain(res_id, outcome_reason=reason_str)
            if g_res_id:
                global_ledger.mark_reservation_failed(g_res_id, error_code=reason_str, dispatched=True)

    ok_res, primary_res_id, res_err = _reserve_attempt_cb(1)
    if not ok_res or not primary_res_id:
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "BLOCKED_ADMISSION",
            "blocking_reasons": [str(res_err.get("reason") or "RESERVATION_FAILED")],
            "provider_id": pid,
            "model_id": mid,
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    gw = gateway_override or build_six_provider_gateway(
        provider_id=pid,
        model=mid,
        requires_json_schema=True,
    )
    req = LLMRequest(
        task_id="discovery_hybrid_assessment",
        prompt=prompt,
        system_prompt=sys_prompt,
        provider=pid,
        model=mid,
        response_schema=HYBRID_DISCOVERY_SCHEMA,
        temperature=0.0,
        max_output_tokens=HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
        timeout_seconds=30.0,
        metadata={
            "retry_budget_check": lambda _n: False,  # Single reserved attempt per Discovery call; no unreserved internal retries
            "attempt_reserve_fn": _reserve_attempt_cb,
            "attempt_settle_fn": _settle_attempt_cb,
        },
    )

    try:
        resp: LLMResponse = gw.generate(req)
    except Exception as e:
        if disc_store.get_reservation_status(primary_res_id) == "RESERVED":
            _settle_attempt_cb(primary_res_id, "UNCERTAIN", {"reason": f"DISPATCH_EXCEPTION: {type(e).__name__}"})
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "FAILED",
            "error": str(e),
            "provider_id": pid,
            "model_id": mid,
            "reservation_id": primary_res_id,
            "actual_billed_cost_usd": "UNKNOWN",
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    raw_in = getattr(resp, "input_tokens", None)
    raw_out = getattr(resp, "output_tokens", None)
    if disc_store.get_reservation_status(primary_res_id) == "RESERVED":
        if getattr(resp, "ok", True):
            _settle_attempt_cb(primary_res_id, "CONFIRMED", {"input_tokens": raw_in, "output_tokens": raw_out, "reason": "HTTP_200_CONFIRMED"})
        else:
            _settle_attempt_cb(primary_res_id, "UNCERTAIN", {"reason": getattr(resp, "error_code", None) or "PROVIDER_ERROR"})

    parsed = getattr(resp, "parsed_json", None)
    if not parsed and getattr(resp, "content", None):
        try:
            parsed = json.loads(resp.content)
        except Exception:
            parsed = None

    if not isinstance(parsed, dict) or not getattr(resp, "ok", True):
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "SCHEMA_INVALID",
            "provider_id": pid,
            "model_id": mid,
            "reservation_id": primary_res_id,
            "actual_billed_cost_usd": "UNKNOWN",
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    paid_equiv = (
        round(calculate_cost(input_tokens=int(raw_in), output_tokens=int(raw_out), provider=pid, model=mid), 6)
        if (raw_in is not None and raw_out is not None)
        else "UNKNOWN"
    )
    return ev_record, {
        "assessment_mode": eff_mode,
        "ai_status": "SUCCESS",
        "provider_id": pid,
        "model_id": mid,
        "reservation_id": primary_res_id,
        "local_score": ev_record.strategic_fit_score,
        "local_fit_band": ev_record.fit_band,
        "ai_assessment": {
            "recommended_fit_band": parsed.get("recommended_fit_band", "unknown"),
            "relationship_hypothesis": parsed.get("relationship_hypothesis", "unknown"),
            "discipline_summary": parsed.get("discipline_summary", ""),
            "confidence": parsed.get("confidence", 0.0),
            "reasoning": parsed.get("reasoning", ""),
            "missing_evidence_note": parsed.get("missing_evidence_note", ""),
        },
        "input_tokens": raw_in if raw_in is not None else "UNKNOWN",
        "output_tokens": raw_out if raw_out is not None else "UNKNOWN",
        "paid_equivalent_cost_usd": paid_equiv,
        "actual_billed_cost_usd": "UNKNOWN",
        "pricing_version": preflight["pricing_version"],
        "requires_operator_review": True,
    }
