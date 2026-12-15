"""
sales_engine/llm_gateway/provider_governance.py
PHASE-02M-03: Provider-Aware Account Entitlement, Versioned Pricing,
Quota Management, Free-vs-Paid Policies, Unified Pre-Dispatch Admission,
and Sanitized UI Data Contracts (for PHASE-02M-04).

Reuses six_provider_registry.py, pricing_config.py, research_budget.py,
budget_ledger.py, and GLOBAL_MULTI_PROVIDER_COOLDOWN.
Zero competing financial ledgers, zero credential storage, zero live API calls.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sales_engine.llm_gateway.six_provider_registry import (
    GLOBAL_MULTI_PROVIDER_COOLDOWN,
    MODEL_CAPABILITY_CATALOG,
    ProviderTransport,
    SIX_PROVIDER_SPECS,
    validate_provider_model_admission,
)
from sales_engine.research.pricing_config import ModelPricing, get_strict_model_pricing
from sales_engine.research.research_budget import (
    BUDGET_LEVELS_MICRO_USD,
    BUDGET_LEVEL_ORDER_MULTI_AI,
    MAX_MULTI_AI_CYCLE_MICRO_USD,
    micro_to_usd,
)


class AccountTier(str, Enum):
    FREE = "FREE"
    TRIAL = "TRIAL"
    PAID = "PAID"
    UNKNOWN = "UNKNOWN"


class UsagePolicy(str, Enum):
    FREE_ONLY = "FREE_ONLY"
    PAID_AUTHORIZED = "PAID_AUTHORIZED"
    DISABLED = "DISABLED"


@dataclass(frozen=True)
class ProviderQuotaConfig:
    """Explicit provider/model/account quota configuration (None == UNKNOWN, never unlimited)."""
    rpm: Optional[int] = None
    tpm: Optional[int] = None
    rpd: Optional[int] = None
    daily_tokens: Optional[int] = None
    monthly_requests: Optional[int] = None
    monthly_tokens: Optional[int] = None
    max_concurrent: Optional[int] = 1
    quota_scope: str = "account"  # "account" | "project" | "key_fingerprint" | "model" | "shared_group"
    shared_group_id: Optional[str] = None
    reset_timezone: str = "UTC"
    window_type: str = "rolling"  # "rolling" | "calendar"
    local_observed_only: bool = True  # Explicitly distinguishes local tracking from account-wide quota


@dataclass(frozen=True)
class ProviderAccountConfig:
    """Explicit per-provider governance configuration (stores ZERO raw API credentials)."""
    provider_id: str
    account_tier: AccountTier = AccountTier.UNKNOWN
    usage_policy: UsagePolicy = UsagePolicy.DISABLED
    entitlement_verified: bool = False
    commercial_use_authorized: bool = False
    permitted_data_processing: bool = False
    free_only_guaranteed: bool = False  # True ONLY if provider/account guarantees zero-cost execution
    approved_models: Tuple[str, ...] = ()
    pricing_version: Optional[str] = None
    quota: ProviderQuotaConfig = field(default_factory=ProviderQuotaConfig)
    activation_status: str = "NON_LIVE"
    verified_by: Optional[str] = None
    verified_at: Optional[str] = None


@dataclass(frozen=True)
class SixDimensionUsageRecord:
    """Independent accounting dimensions (never conflates reported tokens with actual monetary billing)."""
    provider_id: str
    model_id: str
    confirmed_input_tokens: int = 0
    confirmed_output_tokens: int = 0
    additional_billable_tokens: int = 0
    paid_equivalent_cost_micro_usd: int = 0
    actual_billed_cost_micro_usd: Optional[int] = None  # None == UNKNOWN (never coerced to 0!)
    active_reserved_micro_usd: int = 0
    uncertain_exposure_micro_usd: int = 0
    quota_requests_consumed: int = 0
    quota_tokens_consumed: int = 0
    pricing_version_frozen: Optional[str] = None

    @property
    def conservative_cumulative_exposure_micro_usd(self) -> int:
        """
        Authoritative conservative admission formula:
        effective_exposure = confirmed_paid_equivalent + active_reserved + uncertain_exposure.
        Verified Free Tier still counts paid-price equivalent toward conservative ceiling
        so Free Tier configuration never weakens financial safety.
        """
        return (
            int(self.paid_equivalent_cost_micro_usd)
            + int(self.active_reserved_micro_usd)
            + int(self.uncertain_exposure_micro_usd)
        )


def compute_provider_request_estimate_micro_usd(
    *,
    provider_id: str,
    model_id: str,
    serialized_input_chars: int,
    max_output_tokens: int,
    additional_billable_tokens: int = 0,
    pricing_override: Optional[ModelPricing] = None,
) -> Tuple[Optional[int], Optional[Dict[str, Any]], Optional[str]]:
    """
    Compute conservative integer micro-USD request estimate using provider-specific
    versioned pricing. Never substitutes Gemini pricing for another provider.
    Returns (micro_usd, frozen_pricing_dict, error_reason).
    """
    pricing = pricing_override or get_strict_model_pricing(provider_id, model_id)
    if pricing is None:
        return (
            None,
            None,
            f"Unknown pricing for '{provider_id}:{model_id}'; refusing Gemini fallback and blocking live dispatch.",
        )

    est_in_tokens = max(1, (int(serialized_input_chars) + 3) // 4)
    est_out_tokens = max(0, int(max_output_tokens))
    est_add_tokens = max(0, int(additional_billable_tokens))

    in_micro = Decimal(est_in_tokens) * Decimal(str(pricing.input_usd_per_1m))
    out_micro = Decimal(est_out_tokens) * Decimal(str(pricing.output_usd_per_1m))
    add_rate = pricing.additional_billable_usd_per_1m if pricing.additional_billable_usd_per_1m is not None else pricing.output_usd_per_1m
    add_micro = Decimal(est_add_tokens) * Decimal(str(add_rate))
    fee_micro = Decimal(str(pricing.request_fee_usd)) * Decimal(1_000_000)

    total = in_micro + out_micro + add_micro + fee_micro
    total_micro = int(total.to_integral_value(rounding=ROUND_CEILING)) if total > Decimal("0") else 0
    return total_micro, pricing.to_frozen_dict(), None


# ---------------------------------------------------------------------------
# Additive Provider Quota Usage Store (Zero GET-Side Mutations)
# ---------------------------------------------------------------------------

class ProviderQuotaStore:
    """
    Tracks local observed provider quota consumption across rolling minute,
    daily, and monthly windows, supporting shared quota groups and explicit
    UNKNOWN-limit blocking. Stores zero API credentials.
    """

    def __init__(self, db_path: Path | str, *, init_db: bool = True):
        self.db_path = Path(db_path)
        if init_db:
            self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS provider_quota_usage_events (
                    event_id TEXT PRIMARY KEY,
                    scope_key TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 1,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    paid_equivalent_micro_usd INTEGER NOT NULL DEFAULT 0,
                    actual_billed_micro_usd INTEGER,
                    pricing_version TEXT,
                    recorded_at_ts REAL NOT NULL,
                    recorded_at_iso TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_quota_events_scope_ts
                    ON provider_quota_usage_events (scope_key, recorded_at_ts DESC);
                """
            )
            conn.commit()

    @staticmethod
    def resolve_scope_key(provider_id: str, model_id: str, quota_cfg: ProviderQuotaConfig) -> str:
        if quota_cfg.quota_scope == "shared_group" and quota_cfg.shared_group_id:
            return f"group:{provider_id.lower()}:{quota_cfg.shared_group_id}"
        if quota_cfg.quota_scope == "model":
            return f"model:{provider_id.lower()}:{model_id.lower()}"
        return f"{quota_cfg.quota_scope}:{provider_id.lower()}"

    def record_usage(
        self,
        *,
        provider_id: str,
        model_id: str,
        quota_cfg: ProviderQuotaConfig,
        token_count: int,
        paid_equivalent_micro_usd: int = 0,
        actual_billed_micro_usd: Optional[int] = None,
        pricing_version: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> str:
        ts = float(now_ts if now_ts is not None else time.time())
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        ev_id = f"qev_{uuid.uuid4().hex[:14]}"
        skey = self.resolve_scope_key(provider_id, model_id, quota_cfg)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO provider_quota_usage_events (
                    event_id, scope_key, provider_id, model_id,
                    request_count, token_count, paid_equivalent_micro_usd,
                    actual_billed_micro_usd, pricing_version,
                    recorded_at_ts, recorded_at_iso
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ev_id, skey, provider_id.lower(), model_id,
                    max(0, int(token_count)), max(0, int(paid_equivalent_micro_usd)),
                    actual_billed_micro_usd, pricing_version, ts, iso,
                ),
            )
            conn.commit()
        return ev_id

    def get_local_window_usage(
        self,
        *,
        provider_id: str,
        model_id: str,
        quota_cfg: ProviderQuotaConfig,
        now_ts: Optional[float] = None,
    ) -> Dict[str, int]:
        """Read-only local observed usage across 1-min, 24-hour, and 30-day rolling windows."""
        if not self.db_path.exists():
            return {"rpm_used": 0, "tpm_used": 0, "rpd_used": 0, "daily_tokens_used": 0, "monthly_requests_used": 0, "monthly_tokens_used": 0}
        ts = float(now_ts if now_ts is not None else time.time())
        skey = self.resolve_scope_key(provider_id, model_id, quota_cfg)
        with self._connect() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_quota_usage_events';"
            ).fetchone()
            if not tbl:
                return {"rpm_used": 0, "tpm_used": 0, "rpd_used": 0, "daily_tokens_used": 0, "monthly_requests_used": 0, "monthly_tokens_used": 0}
            r_min = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 60.0),
            ).fetchone()
            r_day = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 86_400.0),
            ).fetchone()
            r_mon = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 2_592_000.0),
            ).fetchone()
        return {
            "rpm_used": int(r_min[0]),
            "tpm_used": int(r_min[1]),
            "rpd_used": int(r_day[0]),
            "daily_tokens_used": int(r_day[1]),
            "monthly_requests_used": int(r_mon[0]),
            "monthly_tokens_used": int(r_mon[1]),
        }

    def check_quota_admission(
        self,
        *,
        provider_id: str,
        model_id: str,
        quota_cfg: ProviderQuotaConfig,
        projected_tokens: int,
        require_known_limits: bool = True,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        """
        Check local observed quota limits. Never treats UNKNOWN as unlimited when
        require_known_limits=True (blocks uncontrolled dispatch).
        """
        has_any_limit = any(
            v is not None
            for v in (
                quota_cfg.rpm, quota_cfg.tpm, quota_cfg.rpd,
                quota_cfg.daily_tokens, quota_cfg.monthly_requests, quota_cfg.monthly_tokens,
            )
        )
        usage = self.get_local_window_usage(
            provider_id=provider_id, model_id=model_id, quota_cfg=quota_cfg, now_ts=now_ts
        )
        if require_known_limits and not has_any_limit:
            return (
                False,
                f"Required quota bounds for '{provider_id}:{model_id}' are UNKNOWN; refusing uncontrolled dispatch.",
                usage,
            )

        if quota_cfg.rpm is not None and usage["rpm_used"] + 1 > quota_cfg.rpm:
            return False, f"Provider RPM limit reached ({usage['rpm_used']}/{quota_cfg.rpm}).", usage
        if quota_cfg.tpm is not None and usage["tpm_used"] + projected_tokens > quota_cfg.tpm:
            return False, f"Provider TPM limit would be exceeded ({usage['tpm_used']}+{projected_tokens} > {quota_cfg.tpm}).", usage
        if quota_cfg.rpd is not None and usage["rpd_used"] + 1 > quota_cfg.rpd:
            return False, f"Provider RPD limit reached ({usage['rpd_used']}/{quota_cfg.rpd}).", usage
        if quota_cfg.daily_tokens is not None and usage["daily_tokens_used"] + projected_tokens > quota_cfg.daily_tokens:
            return False, f"Provider daily token limit exceeded ({usage['daily_tokens_used']}+{projected_tokens} > {quota_cfg.daily_tokens}).", usage
        if quota_cfg.monthly_requests is not None and usage["monthly_requests_used"] + 1 > quota_cfg.monthly_requests:
            return False, f"Provider monthly request limit reached ({usage['monthly_requests_used']}/{quota_cfg.monthly_requests}).", usage
        if quota_cfg.monthly_tokens is not None and usage["monthly_tokens_used"] + projected_tokens > quota_cfg.monthly_tokens:
            return False, f"Provider monthly token limit exceeded ({usage['monthly_tokens_used']}+{projected_tokens} > {quota_cfg.monthly_tokens}).", usage

        return True, None, usage

    def reserve_quota_slot(
        self,
        *,
        provider_id: str,
        model_id: str,
        quota_cfg: ProviderQuotaConfig,
        projected_tokens: int,
        require_known_limits: bool = True,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Atomically check AND reserve a quota slot in a single BEGIN IMMEDIATE transaction
        to prevent concurrent check-then-dispatch races across threads/requests.
        """
        ts = float(now_ts if now_ts is not None else time.time())
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        ev_id = f"qres_{uuid.uuid4().hex[:14]}"
        skey = self.resolve_scope_key(provider_id, model_id, quota_cfg)

        has_any_limit = any(
            v is not None
            for v in (
                quota_cfg.rpm, quota_cfg.tpm, quota_cfg.rpd,
                quota_cfg.daily_tokens, quota_cfg.monthly_requests, quota_cfg.monthly_tokens,
            )
        )
        if require_known_limits and not has_any_limit:
            return False, f"Required quota bounds for '{provider_id}:{model_id}' are UNKNOWN; refusing uncontrolled dispatch.", None

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            r_min = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 60.0),
            ).fetchone()
            r_day = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 86_400.0),
            ).fetchone()
            r_mon = conn.execute(
                "SELECT COALESCE(SUM(request_count),0), COALESCE(SUM(token_count),0) FROM provider_quota_usage_events WHERE scope_key = ? AND recorded_at_ts > ?;",
                (skey, ts - 2_592_000.0),
            ).fetchone()
            rpm_u, tpm_u = int(r_min[0]), int(r_min[1])
            rpd_u, dtok_u = int(r_day[0]), int(r_day[1])
            mon_u, mtok_u = int(r_mon[0]), int(r_mon[1])

            if quota_cfg.rpm is not None and rpm_u + 1 > quota_cfg.rpm:
                conn.rollback()
                return False, f"Provider RPM limit reached ({rpm_u}/{quota_cfg.rpm}).", None
            if quota_cfg.tpm is not None and tpm_u + projected_tokens > quota_cfg.tpm:
                conn.rollback()
                return False, f"Provider TPM limit would be exceeded ({tpm_u}+{projected_tokens} > {quota_cfg.tpm}).", None
            if quota_cfg.rpd is not None and rpd_u + 1 > quota_cfg.rpd:
                conn.rollback()
                return False, f"Provider RPD limit reached ({rpd_u}/{quota_cfg.rpd}).", None
            if quota_cfg.daily_tokens is not None and dtok_u + projected_tokens > quota_cfg.daily_tokens:
                conn.rollback()
                return False, f"Provider daily token limit exceeded ({dtok_u}+{projected_tokens} > {quota_cfg.daily_tokens}).", None
            if quota_cfg.monthly_requests is not None and mon_u + 1 > quota_cfg.monthly_requests:
                conn.rollback()
                return False, f"Provider monthly request limit reached ({mon_u}/{quota_cfg.monthly_requests}).", None
            if quota_cfg.monthly_tokens is not None and mtok_u + projected_tokens > quota_cfg.monthly_tokens:
                conn.rollback()
                return False, f"Provider monthly token limit exceeded ({mtok_u}+{projected_tokens} > {quota_cfg.monthly_tokens}).", None

            conn.execute(
                """
                INSERT INTO provider_quota_usage_events (
                    event_id, scope_key, provider_id, model_id,
                    request_count, token_count, paid_equivalent_micro_usd,
                    actual_billed_micro_usd, pricing_version,
                    recorded_at_ts, recorded_at_iso
                ) VALUES (?, ?, ?, ?, 1, ?, 0, NULL, 'RESERVED', ?, ?);
                """,
                (ev_id, skey, provider_id.lower(), model_id, max(0, int(projected_tokens)), ts, iso),
            )
            conn.commit()
        return True, None, ev_id

    def settle_quota_slot(self, event_id: str, *, actual_tokens: int, paid_equivalent_micro_usd: int = 0) -> None:
        if not event_id:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE provider_quota_usage_events SET token_count = ?, paid_equivalent_micro_usd = ?, pricing_version = 'SETTLED' WHERE event_id = ?;",
                (max(0, int(actual_tokens)), max(0, int(paid_equivalent_micro_usd)), event_id),
            )
            conn.commit()

    def release_quota_slot(self, event_id: str) -> None:
        """Release ONLY if the HTTP attempt was never dispatched."""
        if not event_id:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM provider_quota_usage_events WHERE event_id = ? AND pricing_version = 'RESERVED';", (event_id,))
            conn.commit()


# ---------------------------------------------------------------------------
# Unified Pre-Dispatch Admission & Prepared UI Data Contracts (PHASE-02M-04)
# ---------------------------------------------------------------------------

def evaluate_pre_dispatch_admission(
    *,
    provider_id: str,
    model_id: str,
    account_cfg: ProviderAccountConfig,
    serialized_input_chars: int,
    max_output_tokens: int,
    additional_billable_tokens: int = 0,
    transport: Optional[ProviderTransport] = None,
    requires_json_schema: bool = True,
    quota_store: Optional[ProviderQuotaStore] = None,
    company_available_micro_usd: Optional[int] = None,
    global_max_request_micro_usd: int = 100_000,  # Preserves USD 0.10/request global ceiling!
    has_blocking_uncertain_attempt: bool = False,
    uncertain_replay_approved: bool = False,
    api_key_for_cooldown: str = "",
    allow_mock_unverified: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Unified fail-closed pre-dispatch admission check enforcing:
    - Provider/model authorization & commercial/privacy eligibility.
    - Explicit FREE_ONLY vs PAID_AUTHORIZED vs DISABLED usage policy (zero silent free->paid!).
    - Provider-specific versioned pricing (zero Gemini pricing fallback for other providers).
    - Global per-request ceiling (USD 0.10/req — NEVER overridden by USD 0.150 company ceiling!).
    - Company cumulative budget ceiling & provider quota availability.
    - Independent provider cooldown & uncertain-replay protection across provider switches.
    """
    pid = (provider_id or "").strip().lower()

    # 1. Usage policy gate
    if account_cfg.usage_policy == UsagePolicy.DISABLED:
        return {"admitted": False, "reason": f"Provider '{pid}' usage policy is DISABLED."}
    if account_cfg.usage_policy == UsagePolicy.FREE_ONLY:
        if account_cfg.account_tier != AccountTier.FREE or not account_cfg.free_only_guaranteed:
            return {
                "admitted": False,
                "reason": (
                    f"FREE_ONLY policy blocked for '{pid}': provider/account cannot guarantee "
                    f"zero-cost execution without silent transition to paid billing."
                ),
            }

    # 2. Uncertain replay protection across provider switches!
    if has_blocking_uncertain_attempt and not uncertain_replay_approved:
        return {
            "admitted": False,
            "reason": (
                "Prior uncertain attempt exists for this company/chunk; switching provider cannot "
                "bypass single-use uncertain replay authorization."
            ),
        }

    # 3. Registry, transport, schema, entitlement, and commercial admission
    ok_reg, err_reg, mspec = validate_provider_model_admission(
        pid,
        model_id,
        transport=transport,
        requires_json_schema=requires_json_schema,
        allow_mock_unverified=allow_mock_unverified,
    )
    if not ok_reg:
        return {"admitted": False, "reason": err_reg}

    # 4. Provider-specific versioned pricing & serialized request bound
    est_micro, frozen_pricing, err_price = compute_provider_request_estimate_micro_usd(
        provider_id=pid,
        model_id=model_id,
        serialized_input_chars=serialized_input_chars,
        max_output_tokens=max_output_tokens,
        additional_billable_tokens=additional_billable_tokens,
    )
    if est_micro is None or frozen_pricing is None:
        return {"admitted": False, "reason": err_price}

    # 5. Global per-request ceiling (USD 0.10) NEVER overridden by USD 0.150 company ceiling!
    if est_micro > global_max_request_micro_usd:
        return {
            "admitted": False,
            "reason": (
                f"Projected request cost (${micro_to_usd(est_micro):.6f}) exceeds global "
                f"per-request ceiling (${micro_to_usd(global_max_request_micro_usd):.3f})."
            ),
            "estimated_micro_usd": est_micro,
            "frozen_pricing": frozen_pricing,
        }

    # 6. Cumulative company budget check (conservative paid-equivalent applies even on Free Tier!)
    if company_available_micro_usd is not None and est_micro > company_available_micro_usd:
        return {
            "admitted": False,
            "reason": (
                f"Company cumulative research budget exhausted: projected ${micro_to_usd(est_micro):.6f} "
                f"> available ${micro_to_usd(company_available_micro_usd):.6f}."
            ),
            "estimated_micro_usd": est_micro,
            "frozen_pricing": frozen_pricing,
        }

    # 7. Independent provider cooldown check
    cd_reg = GLOBAL_MULTI_PROVIDER_COOLDOWN.get_registry(pid)
    cd_key = GLOBAL_MULTI_PROVIDER_COOLDOWN.scope_key(pid, model_id, api_key_for_cooldown)
    cd_st = cd_reg.get_status(cd_key)
    if cd_st.get("cooldown_active"):
        return {
            "admitted": False,
            "reason": f"Provider '{pid}' is in independent cooldown: {cd_st.get('reason') or 'active'}.",
            "estimated_micro_usd": est_micro,
        }

    # 8. Provider quota check
    projected_tokens = max(1, (int(serialized_input_chars) + 3) // 4) + max(0, int(max_output_tokens))
    quota_usage: Dict[str, Any] = {}
    if quota_store is not None:
        ok_q, err_q, quota_usage = quota_store.check_quota_admission(
            provider_id=pid,
            model_id=model_id,
            quota_cfg=account_cfg.quota,
            projected_tokens=projected_tokens,
            require_known_limits=not allow_mock_unverified,
            now_ts=now_ts,
        )
        if not ok_q:
            return {"admitted": False, "reason": err_q, "quota_usage": quota_usage}

    # Compute actual billed cost expectation: 0 ONLY on verified FREE tier, else UNKNOWN until billed
    expected_actual_billed_micro = 0 if (account_cfg.account_tier == AccountTier.FREE and account_cfg.free_only_guaranteed) else None

    return {
        "admitted": True,
        "provider_id": pid,
        "model_id": model_id,
        "estimated_paid_equivalent_micro_usd": est_micro,
        "expected_actual_billed_micro_usd": expected_actual_billed_micro,
        "frozen_pricing": frozen_pricing,
        "quota_usage": quota_usage,
        "local_quota_caveat": "Local observed usage only; cannot guarantee account-wide quota shared with external clients.",
    }


def build_admin_providers_view(
    *,
    account_configs: Optional[Dict[str, ProviderAccountConfig]] = None,
    quota_store: Optional[ProviderQuotaStore] = None,
    llm_db_path: Optional[Union[str, os.PathLike[str]]] = None,
    sales_db_path: Optional[Union[str, os.PathLike[str]]] = None,
) -> Dict[str, Any]:
    """
    Prepared read-only, zero-mutation, sanitized data contract for
    Administration -> AI Providers & Models UI (PHASE-02M-04 / STAB-03).
    """
    from sales_engine.llm_gateway.financial_governance import build_provider_financial_summary

    res_db = quota_store.db_path if quota_store is not None else None
    eff_llm_db = Path(llm_db_path) if llm_db_path is not None else (
        Path(os.environ["SALESAI_LLM_USAGE_DB"]) if os.environ.get("SALESAI_LLM_USAGE_DB") else None
    )
    eff_sales_db = Path(sales_db_path) if sales_db_path is not None else (
        Path(os.environ["SALES_OUTREACH_DB"]) if os.environ.get("SALES_OUTREACH_DB") else None
    )
    fin_summary = build_provider_financial_summary(
        llm_db_path=eff_llm_db,
        research_db_path=res_db,
        sales_db_path=eff_sales_db,
    )
    fin_providers = fin_summary.get("providers", {})

    cfgs = account_configs or {}
    providers_out: List[Dict[str, Any]] = []
    for pid, spec in SIX_PROVIDER_SPECS.items():
        acfg = cfgs.get(pid, ProviderAccountConfig(provider_id=pid))
        cred_present = bool((os.environ.get(spec.env_var) or "").strip())
        models = [m for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid]
        cd_reg = GLOBAL_MULTI_PROVIDER_COOLDOWN.get_registry(pid)
        default_m = models[0].model_id if models else ""
        cd_st = cd_reg.get_status(GLOBAL_MULTI_PROVIDER_COOLDOWN.scope_key(pid, default_m, ""))
        local_q = (
            quota_store.get_local_window_usage(provider_id=pid, model_id=default_m, quota_cfg=acfg.quota)
            if quota_store is not None
            else None
        )
        pfin = fin_providers.get(pid, {})
        fin_avail = bool(pfin.get("available"))
        providers_out.append({
            "provider_id": pid,
            "display_name": spec.display_name,
            "credential_configured": cred_present,  # Never exposes secret value
            "account_tier": acfg.account_tier.value,
            "usage_policy": acfg.usage_policy.value,
            "entitlement_verified": acfg.entitlement_verified,
            "commercial_activation_status": spec.implementation_status,
            "commercial_blocker": spec.commercial_blocker,
            "cooldown": cd_st,
            "quota_local_observed": local_q,
            "quota_limits_known": any(
                v is not None for v in (acfg.quota.rpm, acfg.quota.tpm, acfg.quota.rpd, acfg.quota.monthly_requests)
            ),
            "models": [
                {
                    "model_id": m.model_id,
                    "transport": m.transport.value,
                    "capability_status": "JSON_SCHEMA" if getattr(m, "supports_json_schema", False) else "TEXT_ONLY",
                    "commercial_eligible": m.commercial_eligibility.value != "PROHIBITED_COMMERCIAL",
                    "privacy_authorized": not m.openrouter_privacy_required,
                    "input_usd_per_1m": m.input_usd_per_1m,
                    "output_usd_per_1m": m.output_usd_per_1m,
                    "pricing_source_date": m.pricing_source_date,
                    "pricing_version": getattr(get_strict_model_pricing(pid, m.model_id), "pricing_version", "UNKNOWN"),
                    "is_verified_pricing": bool(getattr(get_strict_model_pricing(pid, m.model_id), "is_verified_pricing", False)),
                    "entitlement_status": m.entitlement_status.value,
                }
                for m in models
            ],
            "approved_models": list(acfg.approved_models),
            "free_only_guaranteed": acfg.free_only_guaranteed,
            "quota_config": {
                "rpm": acfg.quota.rpm,
                "tpm": acfg.quota.tpm,
                "rpd": acfg.quota.rpd,
                "monthly_requests": acfg.quota.monthly_requests,
            },
            "six_dimension_usage": {
                "confirmed_tokens": pfin.get("confirmed_tokens") if fin_avail else None,
                "paid_equivalent_usd": pfin.get("paid_equivalent_usd") if fin_avail else None,
                "actual_billed_usd": pfin.get("actual_billed_usd") if fin_avail else None,
                "active_reserved_usd": pfin.get("active_reserved_usd") if fin_avail else None,
                "uncertain_exposure_usd": pfin.get("uncertain_exposure_usd") if fin_avail else None,
                "quota_requests_24h": (local_q or {}).get("rpd_used", 0),
            },
            "blocking_reasons": _compute_provider_blocking_reasons(pid, spec, acfg, cred_present, cd_st),
        })
    return {
        "providers": providers_out,
        "unattributed_usage": fin_providers.get("unattributed"),
        "financial_warnings": fin_summary.get("warnings", []),
        "company_budget_tiers": {
            lvl: micro_to_usd(BUDGET_LEVELS_MICRO_USD[lvl]) for lvl in BUDGET_LEVEL_ORDER_MULTI_AI
        },
        "global_policy": {
            "daily_limit_usd": 1.00,
            "monthly_limit_usd": 15.00,
            "max_request_spend_usd": 0.10,
        },
    }


def _compute_provider_blocking_reasons(
    pid: str,
    spec: Any,
    acfg: ProviderAccountConfig,
    cred_present: bool,
    cd_st: Dict[str, Any],
) -> List[str]:
    reasons: List[str] = []
    if not cred_present:
        reasons.append(f"Credential {spec.env_var} not configured")
    if spec.implementation_status not in ("ACTIVE", "IMPLEMENTED"):
        reasons.append(spec.commercial_blocker or f"Commercial activation status is {spec.implementation_status}")
    if acfg.usage_policy == UsagePolicy.DISABLED:
        reasons.append("Usage policy is DISABLED")
    elif acfg.usage_policy == UsagePolicy.FREE_ONLY and (acfg.account_tier != AccountTier.FREE or not acfg.free_only_guaranteed):
        reasons.append("FREE_ONLY policy requires verified FREE tier with free_only_guaranteed")
    if not acfg.entitlement_verified:
        reasons.append("Account entitlement is UNKNOWN / unverified")
    if not any(v is not None for v in (acfg.quota.rpm, acfg.quota.tpm, acfg.quota.rpd, acfg.quota.monthly_requests)):
        reasons.append("Provider quota bounds are UNKNOWN")
    if cd_st.get("cooldown_active"):
        reasons.append(f"In independent cooldown ({cd_st.get('reason') or 'active'})")
    return reasons


class ProviderAccountStore:
    """
    Additive SQLite persistence for Administration -> AI Providers & Models settings.
    Separates draft configuration from active configuration and never stores raw secrets.
    """

    def __init__(self, db_path: Path | str, init_db: bool = True):
        self.db_path = Path(db_path)
        if init_db:
            self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS provider_account_configs (
                    provider_id TEXT NOT NULL,
                    is_draft INTEGER NOT NULL DEFAULT 0,
                    account_tier TEXT NOT NULL DEFAULT 'UNKNOWN',
                    usage_policy TEXT NOT NULL DEFAULT 'DISABLED',
                    free_only_guaranteed INTEGER NOT NULL DEFAULT 0,
                    entitlement_verified INTEGER NOT NULL DEFAULT 0,
                    approved_models_json TEXT NOT NULL DEFAULT '[]',
                    quota_rpm INTEGER,
                    quota_tpm INTEGER,
                    quota_rpd INTEGER,
                    quota_monthly_requests INTEGER,
                    updated_by TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (provider_id, is_draft)
                );

                CREATE TABLE IF NOT EXISTS provider_config_audit_events (
                    event_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def get_effective_config(self, provider_id: str, *, is_draft: bool = False) -> ProviderAccountConfig:
        pid = (provider_id or "").strip().lower()
        row = None
        if self.db_path.exists():
            with self._connect() as conn:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_account_configs';"
                ).fetchone()
                if tbl:
                    row = conn.execute(
                        "SELECT * FROM provider_account_configs WHERE provider_id = ? AND is_draft = ?;",
                        (pid, 1 if is_draft else 0),
                    ).fetchone()
        if row:
            try:
                models = tuple(json.loads(row["approved_models_json"] or "[]"))
            except Exception:
                models = ()
            return ProviderAccountConfig(
                provider_id=pid,
                account_tier=AccountTier(row["account_tier"]),
                usage_policy=UsagePolicy(row["usage_policy"]),
                free_only_guaranteed=bool(row["free_only_guaranteed"]),
                entitlement_verified=bool(row["entitlement_verified"]),
                approved_models=models,
                quota=ProviderQuotaConfig(
                    rpm=row["quota_rpm"],
                    tpm=row["quota_tpm"],
                    rpd=row["quota_rpd"],
                    monthly_requests=row["quota_monthly_requests"],
                ),
            )
        return ProviderAccountConfig(provider_id=pid)

    def get_all_effective_configs(self, *, is_draft: bool = False) -> Dict[str, ProviderAccountConfig]:
        return {pid: self.get_effective_config(pid, is_draft=is_draft) for pid in SIX_PROVIDER_SPECS}

    def save_config(
        self,
        *,
        provider_id: str,
        account_tier: str,
        usage_policy: str,
        free_only_guaranteed: bool = False,
        entitlement_verified: bool = False,
        approved_models: Optional[List[str]] = None,
        quota_rpm: Optional[int] = None,
        quota_tpm: Optional[int] = None,
        quota_rpd: Optional[int] = None,
        quota_monthly_requests: Optional[int] = None,
        is_draft: bool = True,
        actor_id: str,
    ) -> Tuple[bool, str]:
        pid = (provider_id or "").strip().lower()
        if pid not in SIX_PROVIDER_SPECS:
            return False, f"Unknown provider '{provider_id}'."
        if not actor_id or not actor_id.strip():
            return False, "Authenticated operator actor_id is required."

        try:
            tier_enum = AccountTier(account_tier.strip().upper())
            policy_enum = UsagePolicy(usage_policy.strip().upper())
        except ValueError as exc:
            return False, f"Invalid account_tier or usage_policy: {exc}"

        spec = SIX_PROVIDER_SPECS[pid]
        valid_models = {m.model_id for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid}
        clean_models = [m.strip() for m in (approved_models or []) if m and m.strip()]
        invalid_models = [m for m in clean_models if m not in valid_models]
        if invalid_models:
            return False, f"Invalid model(s) for '{pid}': {', '.join(invalid_models)}"

        for qname, qval in (("RPM", quota_rpm), ("TPM", quota_tpm), ("RPD", quota_rpd), ("Monthly", quota_monthly_requests)):
            if qval is not None and int(qval) < 0:
                return False, f"Quota {qname} must be non-negative."

        if not is_draft and policy_enum != UsagePolicy.DISABLED:
            if spec.implementation_status not in ("ACTIVE", "IMPLEMENTED"):
                return False, (
                    f"Cannot activate '{spec.display_name}' ({spec.implementation_status}): "
                    f"{spec.commercial_blocker or 'commercial/privacy activation prerequisites not met.'}"
                )
            if tier_enum == AccountTier.UNKNOWN:
                return False, "Account tier cannot be UNKNOWN when activating a non-disabled usage policy."
            if not entitlement_verified:
                return False, "Explicit account entitlement verification is required before activating a usage policy."
            if policy_enum == UsagePolicy.FREE_ONLY and (tier_enum != AccountTier.FREE or not free_only_guaranteed):
                return False, "FREE_ONLY active policy requires AccountTier=FREE and free_only_guaranteed=True."
            if policy_enum == UsagePolicy.PAID_AUTHORIZED and tier_enum not in (AccountTier.PAID, AccountTier.TRIAL):
                return False, "PAID_AUTHORIZED active policy requires AccountTier=PAID or TRIAL."
            if not any(qval is not None and int(qval) > 0 for qval in (quota_rpm, quota_tpm, quota_rpd, quota_monthly_requests)):
                return False, "At least one positive quota bound (RPM, TPM, RPD, or Monthly) is required for an active policy."

            pid_models = [m for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid]
            models_to_check = [m for m in pid_models if m.model_id in clean_models] if clean_models else pid_models
            eligible_models = [m for m in models_to_check if m.commercial_eligibility.value != "PROHIBITED_COMMERCIAL"]
            if clean_models and len(eligible_models) != len(models_to_check):
                return False, f"Selected model(s) for '{pid}' are not commercially eligible."
            if not eligible_models:
                return False, f"No commercially eligible models available for '{pid}'."
            if policy_enum == UsagePolicy.PAID_AUTHORIZED:
                priced = [m for m in eligible_models if get_strict_model_pricing(pid, m.model_id) is not None]
                if clean_models and len(priced) != len(eligible_models):
                    return False, f"Selected model(s) for '{pid}' lack verified pricing for PAID_AUTHORIZED policy."
                if not priced:
                    return False, f"No models with known pricing available for '{pid}' PAID_AUTHORIZED policy."

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO provider_account_configs (
                    provider_id, is_draft, account_tier, usage_policy, free_only_guaranteed,
                    entitlement_verified, approved_models_json,
                    quota_rpm, quota_tpm, quota_rpd, quota_monthly_requests,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id, is_draft) DO UPDATE SET
                    account_tier = excluded.account_tier,
                    usage_policy = excluded.usage_policy,
                    free_only_guaranteed = excluded.free_only_guaranteed,
                    entitlement_verified = excluded.entitlement_verified,
                    approved_models_json = excluded.approved_models_json,
                    quota_rpm = excluded.quota_rpm,
                    quota_tpm = excluded.quota_tpm,
                    quota_rpd = excluded.quota_rpd,
                    quota_monthly_requests = excluded.quota_monthly_requests,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at;
                """,
                (
                    pid, 1 if is_draft else 0, tier_enum.value, policy_enum.value,
                    1 if free_only_guaranteed else 0, 1 if entitlement_verified else 0,
                    json.dumps(clean_models),
                    quota_rpm, quota_tpm, quota_rpd, quota_monthly_requests,
                    actor_id, now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO provider_config_audit_events (
                    event_id, provider_id, action, actor_id, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    f"pcfg_{uuid.uuid4().hex[:14]}", pid,
                    "SAVE_DRAFT" if is_draft else "ACTIVATE_CONFIG",
                    actor_id,
                    json.dumps({
                        "account_tier": tier_enum.value,
                        "usage_policy": policy_enum.value,
                        "free_only_guaranteed": free_only_guaranteed,
                        "entitlement_verified": entitlement_verified,
                        "approved_models": clean_models,
                    }),
                    now_iso,
                ),
            )
            conn.commit()
        mode_lbl = "draft" if is_draft else "active"
        return True, f"Saved {mode_lbl} governance configuration for {spec.display_name}."
