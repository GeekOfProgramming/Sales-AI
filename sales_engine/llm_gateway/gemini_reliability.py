"""
sales_engine/llm_gateway/gemini_reliability.py
Centralized, bounded Gemini retry policy, error classification, Retry-After
parsing (numeric + HTTP-date), and thread-safe in-memory cooldown registry.

Cooldown storage scope:
- In-memory per process (resets cleanly on process restart).
- Scoped by (provider_id, model, sha256_prefix(api_key)) without storing or
  logging any raw credential value.
- No background worker, no automatic scheduling, no silent fallback.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import httpx

from sales_engine.llm_gateway.rate_limit_diagnostics import classify_http_429

ENV_MAX_ATTEMPTS = "SALESAI_GEMINI_RETRY_MAX_ATTEMPTS"
ENV_INITIAL_BACKOFF = "SALESAI_GEMINI_RETRY_INITIAL_BACKOFF_SECONDS"
ENV_BACKOFF_MULTIPLIER = "SALESAI_GEMINI_RETRY_BACKOFF_MULTIPLIER"
ENV_MAX_BASE_BACKOFF = "SALESAI_GEMINI_RETRY_MAX_BASE_BACKOFF_SECONDS"
ENV_JITTER_RATIO = "SALESAI_GEMINI_RETRY_JITTER_RATIO"
ENV_REQUEST_TIMEOUT = "SALESAI_GEMINI_REQUEST_TIMEOUT_SECONDS"
ENV_TOTAL_DEADLINE = "SALESAI_GEMINI_TOTAL_DEADLINE_SECONDS"
ENV_COOLDOWN_SECONDS = "SALESAI_GEMINI_COOLDOWN_SECONDS"

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_INITIAL_BACKOFF_SECONDS = 5.0
DEFAULT_BACKOFF_MULTIPLIER = 2.0
DEFAULT_MAX_BASE_BACKOFF_SECONDS = 40.0
DEFAULT_JITTER_RATIO = 0.20
DEFAULT_REQUEST_TIMEOUT_CEILING_SECONDS = 90.0
DEFAULT_TOTAL_DEADLINE_SECONDS = 270.0
DEFAULT_COOLDOWN_SECONDS = 60.0


@dataclass(frozen=True)
class GeminiRetryPolicy:
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    initial_backoff_seconds: float = DEFAULT_INITIAL_BACKOFF_SECONDS
    backoff_multiplier: float = DEFAULT_BACKOFF_MULTIPLIER
    max_base_backoff_seconds: float = DEFAULT_MAX_BASE_BACKOFF_SECONDS
    jitter_ratio: float = DEFAULT_JITTER_RATIO
    request_timeout_ceiling_seconds: float = DEFAULT_REQUEST_TIMEOUT_CEILING_SECONDS
    total_deadline_seconds: float = DEFAULT_TOTAL_DEADLINE_SECONDS
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS

    def compute_backoff(
        self,
        attempt_number: int,
        *,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> float:
        """Compute bounded exponential backoff with symmetric jitter for 1-indexed attempt."""
        exp_index = max(0, int(attempt_number) - 1)
        base = min(
            self.max_base_backoff_seconds,
            self.initial_backoff_seconds * (self.backoff_multiplier ** exp_index),
        )
        if self.jitter_ratio <= 0.0 or base <= 0.0:
            return max(0.0, base)
        jitter = base * rng(-self.jitter_ratio, self.jitter_ratio)
        return max(0.0, base + jitter)


def _parse_int_cfg(name: str, raw: Any, default: int, *, min_val: int, max_val: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {name}: boolean values are not permitted.")
    try:
        val = int(raw)
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError(f"Invalid {name}: must be an integer.")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name} '{raw}': must be an integer in [{min_val}, {max_val}].") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"Invalid {name} '{raw}': must be in [{min_val}, {max_val}].")
    return val


def _parse_float_cfg(name: str, raw: Any, default: float, *, min_val: float, max_val: float) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {name}: boolean values are not permitted.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name} '{raw}': must be a finite number.") from exc
    if not math.isfinite(val) or val < min_val or val > max_val:
        raise ValueError(f"Invalid {name} '{raw}': must be finite and in [{min_val}, {max_val}].")
    return val


def resolve_gemini_retry_policy(
    *,
    max_attempts: Optional[int] = None,
    initial_backoff_seconds: Optional[float] = None,
    backoff_multiplier: Optional[float] = None,
    max_base_backoff_seconds: Optional[float] = None,
    jitter_ratio: Optional[float] = None,
    request_timeout_ceiling_seconds: Optional[float] = None,
    total_deadline_seconds: Optional[float] = None,
    cooldown_seconds: Optional[float] = None,
) -> GeminiRetryPolicy:
    """Resolve and strictly validate Gemini retry policy (fail closed on malformed config)."""
    ma = _parse_int_cfg(
        ENV_MAX_ATTEMPTS,
        max_attempts if max_attempts is not None else os.environ.get(ENV_MAX_ATTEMPTS),
        DEFAULT_MAX_ATTEMPTS,
        min_val=1,
        max_val=10,
    )
    ib = _parse_float_cfg(
        ENV_INITIAL_BACKOFF,
        initial_backoff_seconds if initial_backoff_seconds is not None else os.environ.get(ENV_INITIAL_BACKOFF),
        DEFAULT_INITIAL_BACKOFF_SECONDS,
        min_val=0.0,
        max_val=120.0,
    )
    bm = _parse_float_cfg(
        ENV_BACKOFF_MULTIPLIER,
        backoff_multiplier if backoff_multiplier is not None else os.environ.get(ENV_BACKOFF_MULTIPLIER),
        DEFAULT_BACKOFF_MULTIPLIER,
        min_val=1.0,
        max_val=5.0,
    )
    mb = _parse_float_cfg(
        ENV_MAX_BASE_BACKOFF,
        max_base_backoff_seconds if max_base_backoff_seconds is not None else os.environ.get(ENV_MAX_BASE_BACKOFF),
        DEFAULT_MAX_BASE_BACKOFF_SECONDS,
        min_val=0.0,
        max_val=300.0,
    )
    if mb < ib:
        raise ValueError(
            f"Invalid {ENV_MAX_BASE_BACKOFF} ({mb}): must be >= {ENV_INITIAL_BACKOFF} ({ib})."
        )
    jr = _parse_float_cfg(
        ENV_JITTER_RATIO,
        jitter_ratio if jitter_ratio is not None else os.environ.get(ENV_JITTER_RATIO),
        DEFAULT_JITTER_RATIO,
        min_val=0.0,
        max_val=0.5,
    )
    rt = _parse_float_cfg(
        ENV_REQUEST_TIMEOUT,
        request_timeout_ceiling_seconds if request_timeout_ceiling_seconds is not None else os.environ.get(ENV_REQUEST_TIMEOUT),
        DEFAULT_REQUEST_TIMEOUT_CEILING_SECONDS,
        min_val=1.0,
        max_val=300.0,
    )
    td = _parse_float_cfg(
        ENV_TOTAL_DEADLINE,
        total_deadline_seconds if total_deadline_seconds is not None else os.environ.get(ENV_TOTAL_DEADLINE),
        DEFAULT_TOTAL_DEADLINE_SECONDS,
        min_val=1.0,
        max_val=900.0,
    )
    if td < rt:
        raise ValueError(
            f"Invalid {ENV_TOTAL_DEADLINE} ({td}): must be >= {ENV_REQUEST_TIMEOUT} ({rt})."
        )
    cd = _parse_float_cfg(
        ENV_COOLDOWN_SECONDS,
        cooldown_seconds if cooldown_seconds is not None else os.environ.get(ENV_COOLDOWN_SECONDS),
        DEFAULT_COOLDOWN_SECONDS,
        min_val=0.0,
        max_val=600.0,
    )
    return GeminiRetryPolicy(
        max_attempts=ma,
        initial_backoff_seconds=ib,
        backoff_multiplier=bm,
        max_base_backoff_seconds=mb,
        jitter_ratio=jr,
        request_timeout_ceiling_seconds=rt,
        total_deadline_seconds=td,
        cooldown_seconds=cd,
    )


def parse_retry_after_header(
    headers: Optional[Mapping[str, str]],
    *,
    now_epoch: Optional[float] = None,
) -> Optional[float]:
    """
    Parse Retry-After header supporting both numeric seconds and RFC 7231 HTTP-date.
    Does NOT shorten valid provider-required waiting intervals.
    """
    if not headers:
        return None
    raw_val = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            raw_val = v
            break
    if raw_val is None:
        return None
    s_val = str(raw_val).strip()
    if not s_val:
        return None

    # 1. Numeric seconds
    try:
        sec = float(s_val)
        if math.isfinite(sec) and sec >= 0.0:
            return sec
        return None
    except ValueError:
        pass

    # 2. HTTP-date (RFC 7231)
    try:
        dt = parsedate_to_datetime(s_val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_ts = time.time() if now_epoch is None else now_epoch
        delta = dt.timestamp() - now_ts
        return max(0.0, delta)
    except Exception:
        return None


@dataclass(frozen=True)
class GeminiFailureClassification:
    category: str
    retryable: bool
    uncertain_execution: bool
    reason: str
    retry_after_seconds: Optional[float] = None
    potential_usage_incurred: bool = False


def classify_gemini_http_failure(
    resp: httpx.Response,
    *,
    now_epoch: Optional[float] = None,
) -> GeminiFailureClassification:
    """Classify an HTTP error response from Gemini for bounded retry eligibility."""
    status = resp.status_code
    headers = dict(resp.headers) if hasattr(resp, "headers") else {}
    retry_after = parse_retry_after_header(headers, now_epoch=now_epoch)

    err_msg = ""
    err_code = None
    err_type = None
    try:
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            err_msg = str(body["error"].get("message", ""))
            err_code = body["error"].get("code")
            err_type = body["error"].get("type")
    except Exception:
        pass

    if status in (401, 403):
        return GeminiFailureClassification(
            category="AUTH_ERROR",
            retryable=False,
            uncertain_execution=False,
            reason=f"Authentication/authorization error (HTTP {status})",
        )

    if status in (400, 404, 422):
        return GeminiFailureClassification(
            category="INVALID_REQUEST",
            retryable=False,
            uncertain_execution=False,
            reason=f"Invalid request or configuration (HTTP {status})",
        )

    if status == 429:
        diag = classify_http_429(
            status_code=429,
            error_code=err_code,
            error_type=err_type,
            error_message=err_msg,
            headers=headers,
            provider_id="gemini",
        )
        if diag.cause_category == "ACCOUNT_QUOTA":
            return GeminiFailureClassification(
                category="QUOTA_EXHAUSTED",
                retryable=False,
                uncertain_execution=False,
                reason="Account quota or billing credits exhausted (HTTP 429)",
                retry_after_seconds=retry_after,
            )
        if diag.cause_category in ("REQUEST_RATE_LIMIT", "UPSTREAM_CAPACITY") or retry_after is not None:
            return GeminiFailureClassification(
                category="TEMPORARY_RATE_LIMIT",
                retryable=True,
                uncertain_execution=False,
                reason=f"Confirmed temporary rate limit ({diag.cause_category}, HTTP 429)",
                retry_after_seconds=retry_after,
                potential_usage_incurred=False,
            )
        return GeminiFailureClassification(
            category="UNKNOWN_RATE_LIMIT",
            retryable=False,
            uncertain_execution=False,
            reason="Unconfirmed HTTP 429 rate limit; failing closed without blind retry",
            retry_after_seconds=retry_after,
            potential_usage_incurred=True,
        )

    if status in (408, 499):
        return GeminiFailureClassification(
            category=f"UNCERTAIN_HTTP_{status}",
            retryable=False,
            uncertain_execution=True,
            reason=f"HTTP {status} request timeout/aborted with uncertain upstream execution; failing closed",
            retry_after_seconds=retry_after,
            potential_usage_incurred=True,
        )

    if status == 503:
        return GeminiFailureClassification(
            category="TRANSIENT_PROVIDER_UNAVAILABLE",
            retryable=True,
            uncertain_execution=False,
            reason="Transient HTTP 503 provider unavailable",
            retry_after_seconds=retry_after,
            potential_usage_incurred=True,
        )

    if status in (500, 502, 504):
        return GeminiFailureClassification(
            category=f"UNCERTAIN_HTTP_{status}",
            retryable=False,
            uncertain_execution=True,
            reason=f"HTTP {status} server/gateway error with uncertain upstream execution; failing closed",
            retry_after_seconds=retry_after,
            potential_usage_incurred=True,
        )

    return GeminiFailureClassification(
        category=f"NON_RETRYABLE_HTTP_{status}",
        retryable=False,
        uncertain_execution=False,
        reason=f"Non-retryable HTTP {status}; retaining potential exposure without proof of non-charge",
        potential_usage_incurred=True,
    )


def classify_gemini_transport_exception(exc: Exception) -> GeminiFailureClassification:
    """
    Classify httpx transport exceptions strictly:
    - ConnectTimeout / ConnectError: confirmed pre-transmission -> retryable.
    - ReadTimeout / WriteTimeout / ambiguous NetworkError: uncertain execution -> NOT retryable.
    """
    if isinstance(exc, httpx.ConnectTimeout):
        return GeminiFailureClassification(
            category="CONNECT_TIMEOUT",
            retryable=True,
            uncertain_execution=False,
            reason="Pre-transmission connection timeout",
            potential_usage_incurred=False,
        )
    if isinstance(exc, httpx.ConnectError):
        return GeminiFailureClassification(
            category="CONNECT_ERROR",
            retryable=True,
            uncertain_execution=False,
            reason="Pre-transmission connection failure",
            potential_usage_incurred=False,
        )
    if isinstance(exc, httpx.ReadTimeout):
        return GeminiFailureClassification(
            category="READ_TIMEOUT",
            retryable=False,
            uncertain_execution=True,
            reason="Read timeout after request transmission; execution outcome uncertain",
            potential_usage_incurred=True,
        )
    if isinstance(exc, httpx.WriteTimeout):
        return GeminiFailureClassification(
            category="WRITE_TIMEOUT",
            retryable=False,
            uncertain_execution=True,
            reason="Write timeout with uncertain transmission state",
            potential_usage_incurred=True,
        )
    if isinstance(exc, httpx.TimeoutException):
        return GeminiFailureClassification(
            category="UNCERTAIN_TIMEOUT",
            retryable=False,
            uncertain_execution=True,
            reason="Timeout with uncertain transmission/execution outcome",
            potential_usage_incurred=True,
        )
    return GeminiFailureClassification(
        category="AMBIGUOUS_NETWORK_ERROR",
        retryable=False,
        uncertain_execution=True,
        reason="Ambiguous network interruption; upstream execution may have occurred",
        potential_usage_incurred=True,
    )


def build_cooldown_scope_key(provider_id: str, model: str, api_key: str) -> str:
    """Build non-reversible cooldown scope key without storing raw credentials."""
    fp = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:12]
    return f"{provider_id.lower()}:{model.strip().lower()}:{fp}"


@dataclass
class _CooldownEntry:
    cooldown_until_mono: float = 0.0
    cooldown_until_utc: Optional[str] = None
    reason: str = ""
    probe_in_flight: bool = False


class GeminiCooldownRegistry:
    """
    Thread-safe in-memory cooldown / circuit-breaker registry for Gemini scopes.
    Blocks concurrent requests during active cooldown, allows one controlled
    recovery probe after cooldown expiry, and clears state on success.
    """

    def __init__(
        self,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_utc_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._lock = threading.RLock()
        self._entries: Dict[str, _CooldownEntry] = {}
        self._monotonic = monotonic_fn
        self._now_utc = now_utc_fn

    def acquire(self, scope_key: str) -> Tuple[bool, Optional[str], str]:
        """
        Attempt to acquire execution slot for scope_key.
        Returns (allowed, next_eligible_retry_utc, reason).
        """
        with self._lock:
            entry = self._entries.get(scope_key)
            if not entry:
                return True, None, ""
            now_m = self._monotonic()
            if now_m < entry.cooldown_until_mono:
                return False, entry.cooldown_until_utc, entry.reason or "Provider cooldown active"
            if entry.probe_in_flight:
                return (
                    False,
                    entry.cooldown_until_utc,
                    "Recovery probe already in flight for this Gemini scope",
                )
            # Allow a single controlled recovery probe
            entry.probe_in_flight = True
            return True, None, "RECOVERY_PROBE"

    def record_success(self, scope_key: str) -> None:
        with self._lock:
            self._entries.pop(scope_key, None)

    def record_cooldown(self, scope_key: str, cooldown_seconds: float, reason: str = "") -> Optional[str]:
        with self._lock:
            if cooldown_seconds <= 0.0:
                self._entries.pop(scope_key, None)
                return None
            until_m = self._monotonic() + cooldown_seconds
            until_utc = (self._now_utc() + timedelta(seconds=cooldown_seconds)).isoformat()
            self._entries[scope_key] = _CooldownEntry(
                cooldown_until_mono=until_m,
                cooldown_until_utc=until_utc,
                reason=reason,
                probe_in_flight=False,
            )
            return until_utc

    def release_probe_without_cooldown(self, scope_key: str) -> None:
        with self._lock:
            entry = self._entries.get(scope_key)
            if entry:
                entry.probe_in_flight = False

    def get_status(self, scope_key: str) -> Dict[str, Any]:
        """Read-only inspection of cooldown state for UI/operator reporting without mutating probes."""
        with self._lock:
            entry = self._entries.get(scope_key)
            if not entry:
                return {
                    "cooldown_active": False,
                    "next_eligible_retry_utc": None,
                    "reason": "",
                    "probe_in_flight": False,
                }
            now_m = self._monotonic()
            active = now_m < entry.cooldown_until_mono or entry.probe_in_flight
            return {
                "cooldown_active": active,
                "next_eligible_retry_utc": entry.cooldown_until_utc if active else None,
                "reason": (
                    "Recovery probe already in flight for this Gemini scope"
                    if (now_m >= entry.cooldown_until_mono and entry.probe_in_flight)
                    else (entry.reason if active else "")
                ),
                "probe_in_flight": bool(entry.probe_in_flight),
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


GLOBAL_GEMINI_COOLDOWN = GeminiCooldownRegistry()
