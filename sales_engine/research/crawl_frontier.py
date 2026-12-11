"""
sales_engine/research/crawl_frontier.py
PHASE-02B-02: Durable Crawl Frontier State Machine, Conservative Retrieval
Failure Classification, and Process-Local Crawl Execution Coordination.

Concurrency note:
- Per-candidate execution locks are process-local (threading.Lock, non-blocking)
  suitable for the single-process local Sales-AI server.
- Durable SQLite run records (`crawl_continuation_runs`) and stale-run reclamation
  provide crash/restart recovery without holding DB transactions across network I/O.
"""

from __future__ import annotations

import email.utils
import hashlib
import socket
import threading
import time
import urllib.error
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Tuple

from sales_engine.research.lead_researcher import SSRFValidationError


class FrontierState(str, Enum):
    PENDING = "PENDING"
    RETRIEVED = "RETRIEVED"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"
    TERMINAL_FAILURE = "TERMINAL_FAILURE"
    SECURITY_BLOCKED = "SECURITY_BLOCKED"
    INCOMPLETE_EXTRACTION = "INCOMPLETE_EXTRACTION"


class RetrievalErrorClass(str, Enum):
    TRANSIENT_NETWORK = "TRANSIENT_NETWORK"
    TIMEOUT = "TIMEOUT"
    HTTP_5XX = "HTTP_5XX"
    RATE_LIMIT = "RATE_LIMIT"
    HTTP_404_410 = "HTTP_404_410"
    AUTH_ACCESS = "AUTH_ACCESS"
    ROBOTS_DISALLOWED = "ROBOTS_DISALLOWED"
    INVALID_URL = "INVALID_URL"
    SSRF_BLOCKED = "SSRF_BLOCKED"
    CROSS_DOMAIN_REDIRECT = "CROSS_DOMAIN_REDIRECT"
    UNSUPPORTED_CONTENT = "UNSUPPORTED_CONTENT"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


@dataclass
class CrawlFrontierEntry:
    candidate_id: str
    authorized_domain: str
    normalized_url: str
    original_url: str
    discovery_source: str = "page_link"
    parent_url: Optional[str] = None
    depth: int = 0
    page_type: str = "OTHER"
    priority_score: int = 40
    frontier_state: str = FrontierState.PENDING.value
    retrieval_status: Optional[str] = None
    extraction_quality_status: Optional[str] = None
    http_status: Optional[int] = None
    attempt_count: int = 0
    last_attempt_at: Optional[str] = None
    last_error_class: Optional[str] = None
    last_error_message: Optional[str] = None
    retry_eligible: bool = False
    next_eligible_retry_at: Optional[str] = None
    source_snapshot_id: Optional[str] = None
    last_snapshot_id: Optional[str] = None
    frozen_context_json: Optional[Dict[str, Any]] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    frontier_entry_id: Optional[str] = None

    def ensure_entry_id(self) -> str:
        if not self.frontier_entry_id:
            raw = f"{self.candidate_id}|{self.authorized_domain}|{self.normalized_url}"
            self.frontier_entry_id = f"fr_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]}"
        return self.frontier_entry_id


# ---------------------------------------------------------------------------
# Process-local per-candidate execution locks (non-blocking, leak-safe)
# ---------------------------------------------------------------------------

_CRAWL_LOCKS_GUARD = threading.Lock()
_CRAWL_LOCKS: Dict[str, threading.Lock] = {}


def acquire_crawl_lock(candidate_id: str) -> bool:
    """Attempt non-blocking acquisition of the per-candidate crawl execution lock."""
    with _CRAWL_LOCKS_GUARD:
        lock = _CRAWL_LOCKS.get(candidate_id)
        if lock is None:
            lock = threading.Lock()
            _CRAWL_LOCKS[candidate_id] = lock
    return lock.acquire(blocking=False)


def release_crawl_lock(candidate_id: str) -> None:
    """Release a previously acquired per-candidate crawl execution lock."""
    with _CRAWL_LOCKS_GUARD:
        lock = _CRAWL_LOCKS.get(candidate_id)
    if lock is not None:
        try:
            lock.release()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Conservative Retrieval Failure Classification & Retry-After Parsing
# ---------------------------------------------------------------------------

def parse_retry_after_seconds(
    retry_after_value: Optional[str],
    *,
    now_ts: Optional[float] = None,
    min_seconds: float = 1.0,
    max_seconds: float = 300.0,
) -> Optional[float]:
    """Parse HTTP Retry-After header (delta-seconds or HTTP-date), clamped to safe bounds."""
    if not retry_after_value:
        return None
    raw = str(retry_after_value).strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs < 0:
            return min_seconds
        return max(min_seconds, min(max_seconds, secs))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            base_now = now_ts if now_ts is not None else time.time()
            delta = dt.timestamp() - base_now
            return max(min_seconds, min(max_seconds, delta))
    except Exception:
        return None
    return None


def classify_retrieval_failure(
    *,
    exc: Optional[Exception] = None,
    http_status: Optional[int] = None,
    headers: Optional[Mapping[str, Any]] = None,
    error_message: Optional[str] = None,
    attempt_count: int = 1,
    max_retry_attempts: int = 3,
    now_ts: Optional[float] = None,
) -> Tuple[RetrievalErrorClass, FrontierState, bool, Optional[str]]:
    """
    Conservatively classify a crawl retrieval failure into:
      (error_class, frontier_state, retry_eligible, next_eligible_retry_at_iso)

    Policy:
    - Terminal (404, 410, 401, 403, unsupported content, invalid URL): NEVER auto-retried.
    - Security (SSRF, cross-domain redirect, robots.txt): NEVER auto-retried.
    - Transient (429, 5xx, timeout, transient network): bounded retries with Retry-After or backoff.
    """
    base_now = now_ts if now_ts is not None else time.time()
    msg = str(error_message or (str(exc) if exc is not None else "")).strip()
    msg_lower = msg.lower()

    retry_after_raw: Optional[str] = None
    if headers:
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                retry_after_raw = str(v)
                break

    if isinstance(exc, urllib.error.HTTPError):
        http_status = http_status or int(getattr(exc, "code", 0) or 0)
        if retry_after_raw is None and getattr(exc, "headers", None):
            retry_after_raw = exc.headers.get("Retry-After")

    # 1. Security / scope blocks (never retried)
    if isinstance(exc, SSRFValidationError) or "cross-domain redirect" in msg_lower or "ssrf" in msg_lower:
        if "cross-domain redirect" in msg_lower:
            return RetrievalErrorClass.CROSS_DOMAIN_REDIRECT, FrontierState.SECURITY_BLOCKED, False, None
        return RetrievalErrorClass.SSRF_BLOCKED, FrontierState.SECURITY_BLOCKED, False, None

    if "robots.txt" in msg_lower or "robots_disallowed" in msg_lower:
        return RetrievalErrorClass.ROBOTS_DISALLOWED, FrontierState.SECURITY_BLOCKED, False, None

    # 2. HTTP status classification
    if http_status is not None and http_status > 0:
        if http_status in (404, 410):
            return RetrievalErrorClass.HTTP_404_410, FrontierState.TERMINAL_FAILURE, False, None
        if http_status in (401, 403, 407):
            return RetrievalErrorClass.AUTH_ACCESS, FrontierState.TERMINAL_FAILURE, False, None
        if http_status == 429:
            can_retry = attempt_count < max_retry_attempts
            delay = parse_retry_after_seconds(retry_after_raw, now_ts=base_now) or min(60.0, 5.0 * (2 ** max(0, attempt_count - 1)))
            next_iso = datetime.fromtimestamp(base_now + delay, tz=timezone.utc).isoformat() if can_retry else None
            return RetrievalErrorClass.RATE_LIMIT, FrontierState.TRANSIENT_FAILURE, can_retry, next_iso
        if 500 <= http_status <= 599:
            can_retry = attempt_count < max_retry_attempts
            delay = parse_retry_after_seconds(retry_after_raw, now_ts=base_now) or min(60.0, 5.0 * (2 ** max(0, attempt_count - 1)))
            next_iso = datetime.fromtimestamp(base_now + delay, tz=timezone.utc).isoformat() if can_retry else None
            return RetrievalErrorClass.HTTP_5XX, FrontierState.TRANSIENT_FAILURE, can_retry, next_iso
        if 400 <= http_status <= 499:
            return RetrievalErrorClass.INVALID_URL, FrontierState.TERMINAL_FAILURE, False, None

    # 3. Timeout & transient network errors
    if isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in msg_lower or "timeout" in msg_lower:
        can_retry = attempt_count < max_retry_attempts
        delay = min(60.0, 5.0 * (2 ** max(0, attempt_count - 1)))
        next_iso = datetime.fromtimestamp(base_now + delay, tz=timezone.utc).isoformat() if can_retry else None
        return RetrievalErrorClass.TIMEOUT, FrontierState.TRANSIENT_FAILURE, can_retry, next_iso

    if isinstance(exc, (urllib.error.URLError, ConnectionError, OSError)):
        can_retry = attempt_count < max_retry_attempts
        delay = min(60.0, 5.0 * (2 ** max(0, attempt_count - 1)))
        next_iso = datetime.fromtimestamp(base_now + delay, tz=timezone.utc).isoformat() if can_retry else None
        return RetrievalErrorClass.TRANSIENT_NETWORK, FrontierState.TRANSIENT_FAILURE, can_retry, next_iso

    if "unsupported content-type" in msg_lower:
        return RetrievalErrorClass.UNSUPPORTED_CONTENT, FrontierState.TERMINAL_FAILURE, False, None

    if "invalid url" in msg_lower:
        return RetrievalErrorClass.INVALID_URL, FrontierState.TERMINAL_FAILURE, False, None

    # Conservative default: do not loop endlessly on unknown exceptions
    return RetrievalErrorClass.UNKNOWN_ERROR, FrontierState.TERMINAL_FAILURE, False, None


def is_retry_window_elapsed(next_eligible_retry_at: Optional[str], *, now_ts: Optional[float] = None) -> bool:
    """Return True if next_eligible_retry_at is None or <= current UTC timestamp."""
    if not next_eligible_retry_at:
        return True
    try:
        dt = datetime.fromisoformat(next_eligible_retry_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cur = now_ts if now_ts is not None else time.time()
        return dt.timestamp() <= cur
    except Exception:
        return True


def sanitize_diagnostic_message(raw_message: Optional[str], max_len: int = 240) -> str:
    """Sanitize a diagnostic string for operator UI display (no raw HTML or secrets)."""
    text = str(raw_message or "").strip()
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text
