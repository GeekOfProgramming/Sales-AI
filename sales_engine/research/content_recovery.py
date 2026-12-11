"""
sales_engine/research/content_recovery.py
PHASE-02B-04: Bounded Static Content Recovery & Fail-Closed Optional Local
Browser-Rendering Adapter Contract.

Security invariants:
- Static HTML retrieval remains primary; static recovery NEVER executes JS.
- Local browser rendering is OPTIONAL, BOUNDED, and DISABLED BY DEFAULT.
- Playwright URL/hostname interception alone cannot guarantee connection-time
  DNS rebinding or WebSocket/service-worker socket enforcement; therefore live
  browser rendering remains disabled unless `connection_time_dns_guard_verified=True`
  is supplied by an OS/proxy-level connection-pinning guard.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from bs4 import BeautifulSoup

from sales_engine.research.content_extraction import (
    ExtractionQualityStatus,
    extract_html_content_with_quality,
)
from sales_engine.research.domain_migration import (
    is_authorized_crawl_host,
    normalize_hostname,
)
from sales_engine.research.lead_researcher import SSRFValidationError, validate_public_url


RECOVERABLE_QUALITY_STATES = frozenset(
    {
        ExtractionQualityStatus.TITLE_ONLY.value,
        ExtractionQualityStatus.EMPTY_BODY.value,
        ExtractionQualityStatus.BOILERPLATE_ONLY.value,
        ExtractionQualityStatus.RENDERING_SUSPECTED.value,
        ExtractionQualityStatus.EXTRACTION_FAILED.value,
    }
)

_MAX_EMBEDDED_JSON_BYTES = 200_000
_MAX_STATIC_RECOVERED_CHARS = 80_000
_MEANINGFUL_JSON_KEYS = frozenset(
    {
        "description", "about", "summary", "headline", "title", "subtitle",
        "body", "content", "text", "services", "service", "capabilities",
        "projects", "address", "streetaddress", "addresslocality",
        "email", "telephone", "phone", "vatid", "taxid", "legalname", "name",
    }
)
_JS_NAG_RE = re.compile(
    r"(?:enable\s+javascript|javascript\s+(?:is\s+required|must\s+be\s+enabled)|browser\s+does\s+not\s+support)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BrowserRenderingPolicy:
    """Explicit bounded limits for optional local browser rendering (disabled by default)."""
    enabled: bool = False
    connection_time_dns_guard_verified: bool = False
    max_rendered_pages_per_crawl: int = 3
    per_page_timeout_seconds: float = 10.0
    total_rendering_runtime_seconds: float = 25.0
    max_browser_network_requests: int = 15
    max_downloaded_response_bytes: int = 1_000_000
    max_rendered_output_chars: int = 150_000
    max_concurrent_sessions: int = 1
    allow_downloads: bool = False
    allow_service_workers: bool = False
    allow_websockets: bool = False
    isolated_context_only: bool = True


@dataclass
class BrowserRenderingAvailability:
    status: str  # "DISABLED_BY_POLICY", "DISABLED_SECURITY_PREREQUISITE", "UNAVAILABLE_DEPENDENCY", "READY_MOCK_OR_VERIFIED"
    playwright_installed: bool
    enabled_by_policy: bool
    connection_time_dns_guard_verified: bool
    can_render: bool
    blocker_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "playwright_installed": self.playwright_installed,
            "enabled_by_policy": self.enabled_by_policy,
            "connection_time_dns_guard_verified": self.connection_time_dns_guard_verified,
            "can_render": self.can_render,
            "blocker_reason": self.blocker_reason,
        }


def get_local_browser_rendering_availability(
    policy: Optional[BrowserRenderingPolicy] = None,
) -> BrowserRenderingAvailability:
    """Assess whether safe local browser rendering is currently available."""
    pol = policy or BrowserRenderingPolicy()
    pw_installed = bool(importlib.util.find_spec("playwright"))

    if not pol.enabled:
        return BrowserRenderingAvailability(
            status="DISABLED_BY_POLICY",
            playwright_installed=pw_installed,
            enabled_by_policy=False,
            connection_time_dns_guard_verified=pol.connection_time_dns_guard_verified,
            can_render=False,
            blocker_reason=(
                "Local browser rendering is disabled by default. Static HTML and safe static "
                "recovery (JSON-LD / embedded JSON) remain active."
            ),
        )

    if not pol.connection_time_dns_guard_verified:
        return BrowserRenderingAvailability(
            status="DISABLED_SECURITY_PREREQUISITE",
            playwright_installed=pw_installed,
            enabled_by_policy=True,
            connection_time_dns_guard_verified=False,
            can_render=False,
            blocker_reason=(
                "Blocked: hostname interception alone cannot guarantee connection-time DNS rebinding "
                "and WebSocket/service-worker socket enforcement without an OS/proxy connection-pinning guard."
            ),
        )

    if not pw_installed:
        return BrowserRenderingAvailability(
            status="UNAVAILABLE_DEPENDENCY",
            playwright_installed=False,
            enabled_by_policy=True,
            connection_time_dns_guard_verified=True,
            can_render=False,
            blocker_reason="Playwright dependency is not installed in the active environment.",
        )

    return BrowserRenderingAvailability(
        status="READY_VERIFIED",
        playwright_installed=True,
        enabled_by_policy=True,
        connection_time_dns_guard_verified=True,
        can_render=True,
        blocker_reason=None,
    )


def validate_browser_network_request(
    url: str,
    authorized_domain: str,
    *,
    resource_type: str = "document",
    is_websocket: bool = False,
    is_service_worker: bool = False,
    validate_dns: bool = True,
) -> Tuple[bool, Optional[str]]:
    """
    Enforce identical authorized network scope and SSRF protections on every
    browser request (document, redirect, subresource, XHR/fetch, frame).
    """
    if is_websocket:
        return False, "WebSocket connections are prohibited during bounded rendering."
    if is_service_worker:
        return False, "Service workers are prohibited during bounded rendering."

    parsed = urllib.parse.urlsplit(url or "")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"Disallowed browser request scheme '{scheme}'."

    if parsed.username or parsed.password:
        return False, "Embedded credentials in browser request URL are prohibited."

    target_host = normalize_hostname(url)
    if not target_host:
        return False, "Malformed hostname, IP literal, or unsafe port in browser request."

    if not is_authorized_crawl_host(target_host, authorized_domain):
        return False, (
            f"Unauthorized third-party {resource_type} request blocked: "
            f"'{target_host}' is outside authorized domain '{authorized_domain}'."
        )

    if validate_dns:
        try:
            validate_public_url(url)
        except SSRFValidationError as exc:
            return False, f"SSRF network guard blocked browser {resource_type}: {exc}"

    return True, None


@dataclass
class ContentRecoveryResult:
    original_retrieval_status: str
    original_extraction_quality: str
    recovery_method: str  # "static_json_ld", "static_embedded_json", "static_accessible", "local_browser_rendering", "none"
    recovery_succeeded: bool
    recovered_text: str = ""
    recovery_quality: str = ExtractionQualityStatus.EXTRACTION_FAILED.value
    recovery_failure_reason: Optional[str] = None
    content_fingerprint: Optional[str] = None
    network_request_count: int = 0
    is_mocked_renderer: bool = False

    def to_metadata_dict(self) -> Dict[str, Any]:
        return {
            "original_retrieval_status": self.original_retrieval_status,
            "original_extraction_quality": self.original_extraction_quality,
            "recovery_method": self.recovery_method,
            "recovery_succeeded": self.recovery_succeeded,
            "recovery_quality": self.recovery_quality,
            "recovery_failure_reason": self.recovery_failure_reason,
            "content_fingerprint": self.content_fingerprint,
            "network_request_count": self.network_request_count,
            "is_mocked_renderer": self.is_mocked_renderer,
        }


# ---------------------------------------------------------------------------
# 1. Safe Static Content Recovery (Zero JS Execution)
# ---------------------------------------------------------------------------

def _collect_json_strings(obj: Any, out: List[str], *, depth: int = 0, max_depth: int = 6) -> None:
    if depth > max_depth or len(out) >= 120:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            k_low = str(k).lower()
            if isinstance(v, str):
                cleaned = re.sub(r"\s+", " ", v).strip()
                if len(cleaned) >= 12 and not cleaned.startswith(("http://", "https://", "/_next/", "data:")):
                    if k_low in _MEANINGFUL_JSON_KEYS or len(cleaned) >= 40:
                        out.append(cleaned)
            elif isinstance(v, (dict, list)):
                _collect_json_strings(v, out, depth=depth + 1, max_depth=max_depth)
    elif isinstance(obj, list):
        for item in obj[:40]:
            _collect_json_strings(item, out, depth=depth + 1, max_depth=max_depth)


def attempt_static_content_recovery(
    html_text: str,
    *,
    url: str,
    http_status: int = 200,
    original_retrieval_status: str = "FETCH_SUCCESS",
    original_extraction_quality: str = ExtractionQualityStatus.TITLE_ONLY.value,
) -> ContentRecoveryResult:
    """
    Attempt safe static recovery from already-fetched HTML without executing JS:
      1. Structured JSON-LD (<script type="application/ld+json">)
      2. Static embedded application JSON (<script id="__NEXT_DATA__"> / type="application/json")
      3. Meaningful accessible HTML attributes / non-nag <noscript> content
    Never treats bare metadata alone as complete company research.
    """
    if not html_text:
        return ContentRecoveryResult(
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
            recovery_method="none",
            recovery_succeeded=False,
            recovery_quality=original_extraction_quality,
            recovery_failure_reason="Raw HTML unavailable for static recovery.",
        )

    soup = BeautifulSoup(html_text, "html.parser")

    # Stage 1: JSON-LD structured data
    ld_snippets: List[str] = []
    for s in soup.find_all("script", type="application/ld+json"):
        raw = (s.string or s.get_text() or "").strip()
        if raw and len(raw) <= _MAX_EMBEDDED_JSON_BYTES:
            try:
                parsed = json.loads(raw)
                _collect_json_strings(parsed, ld_snippets)
            except Exception:
                pass
    ld_text = " | ".join(dict.fromkeys(ld_snippets))[:_MAX_STATIC_RECOVERED_CHARS].strip()
    if ld_text and len(re.findall(r"[A-Za-zÀ-ÿ]{3,}", ld_text)) >= 8:
        fp = hashlib.sha256(ld_text.lower().encode("utf-8")).hexdigest()
        return ContentRecoveryResult(
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
            recovery_method="static_json_ld",
            recovery_succeeded=True,
            recovered_text=ld_text,
            recovery_quality=ExtractionQualityStatus.CONTENT_VALID.value,
            content_fingerprint=fp,
            network_request_count=0,
        )

    # Stage 2: Static embedded JSON data islands (__NEXT_DATA__, application/json)
    app_snippets: List[str] = []
    for s in soup.find_all("script"):
        s_type = (s.get("type") or "").lower()
        s_id = (s.get("id") or "")
        if s_type == "application/json" or s_id in ("__NEXT_DATA__", "__NUXT_DATA__"):
            raw = (s.string or s.get_text() or "").strip()
            if raw and len(raw) <= _MAX_EMBEDDED_JSON_BYTES:
                try:
                    parsed = json.loads(raw)
                    _collect_json_strings(parsed, app_snippets)
                except Exception:
                    pass
    app_text = " ".join(dict.fromkeys(app_snippets))[:_MAX_STATIC_RECOVERED_CHARS].strip()
    if app_text and len(re.findall(r"[A-Za-zÀ-ÿ]{3,}", app_text)) >= 10:
        fp = hashlib.sha256(app_text.lower().encode("utf-8")).hexdigest()
        return ContentRecoveryResult(
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
            recovery_method="static_embedded_json",
            recovery_succeeded=True,
            recovered_text=app_text,
            recovery_quality=ExtractionQualityStatus.CONTENT_VALID.value,
            content_fingerprint=fp,
            network_request_count=0,
        )

    # Stage 3: Meaningful accessible HTML / non-nag noscript content (never bare meta alone)
    ns_parts: List[str] = []
    for ns in soup.find_all("noscript"):
        txt = re.sub(r"\s+", " ", ns.get_text(" ", strip=True)).strip()
        if txt and not _JS_NAG_RE.search(txt):
            ns_parts.append(txt)
    ns_text = " ".join(ns_parts)[:_MAX_STATIC_RECOVERED_CHARS].strip()
    if ns_text and len(re.findall(r"[A-Za-zÀ-ÿ]{3,}", ns_text)) >= 12:
        fp = hashlib.sha256(ns_text.lower().encode("utf-8")).hexdigest()
        return ContentRecoveryResult(
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
            recovery_method="static_accessible",
            recovery_succeeded=True,
            recovered_text=ns_text,
            recovery_quality=ExtractionQualityStatus.CONTENT_VALID.value,
            content_fingerprint=fp,
            network_request_count=0,
        )

    return ContentRecoveryResult(
        original_retrieval_status=original_retrieval_status,
        original_extraction_quality=original_extraction_quality,
        recovery_method="none",
        recovery_succeeded=False,
        recovery_quality=original_extraction_quality,
        recovery_failure_reason=(
            "Safe static recovery (JSON-LD, embedded JSON, accessible HTML) found no substantive body content."
        ),
        network_request_count=0,
    )


# ---------------------------------------------------------------------------
# 2. Optional Local Browser Adapter Interface & Bounded Recovery Orchestrator
# ---------------------------------------------------------------------------

class BaseBrowserRenderingAdapter:
    """Interface for an optional, isolated, bounded local browser renderer."""

    is_mocked: bool = False

    def render_url(
        self,
        url: str,
        *,
        authorized_domain: str,
        policy: BrowserRenderingPolicy,
        request_validator: Callable[..., Tuple[bool, Optional[str]]],
    ) -> Tuple[Optional[str], int, Optional[str]]:
        """Return (rendered_html_or_None, network_request_count, error_message_or_None)."""
        raise NotImplementedError


class DisabledLocalBrowserAdapter(BaseBrowserRenderingAdapter):
    """Fail-closed default adapter when safe connection-time browser rendering is unavailable."""

    is_mocked: bool = False

    def render_url(
        self,
        url: str,
        *,
        authorized_domain: str,
        policy: BrowserRenderingPolicy,
        request_validator: Callable[..., Tuple[bool, Optional[str]]],
    ) -> Tuple[Optional[str], int, Optional[str]]:
        avail = get_local_browser_rendering_availability(policy)
        return None, 0, avail.blocker_reason or "Local browser rendering is disabled."


class BoundedContentRecoveryService:
    """
    Coordinates bounded content recovery for a single crawl execution:
    - Enforces per-crawl rendered page cap, total runtime cap, network request cap,
      output size cap, and per-URL single-attempt loop prevention.
    - Runs safe static recovery FIRST (zero network requests, zero JS execution).
    - Invokes browser_adapter ONLY when explicitly enabled AND security-verified.
    """

    def __init__(
        self,
        policy: Optional[BrowserRenderingPolicy] = None,
        browser_adapter: Optional[BaseBrowserRenderingAdapter] = None,
        clock_fn: Optional[Callable[[], float]] = None,
    ):
        self.policy = policy or BrowserRenderingPolicy()
        self.browser_adapter = browser_adapter or DisabledLocalBrowserAdapter()
        self.clock = clock_fn or time.time
        self.rendered_pages_used = 0
        self.total_rendering_seconds_used = 0.0
        self.total_browser_requests_used = 0
        self._attempted_urls: Set[str] = set()

    def recover_page(
        self,
        *,
        url: str,
        authorized_domain: str,
        raw_html: Optional[str],
        http_status: int,
        original_retrieval_status: str,
        original_extraction_quality: str,
    ) -> ContentRecoveryResult:
        # Never run recovery on already valid static content
        if original_extraction_quality not in RECOVERABLE_QUALITY_STATES:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason="Page already has valid static content; recovery skipped.",
            )

        # Prevent repeated recovery loops on the same URL within a crawl
        if url in self._attempted_urls:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason="Recovery already attempted for this URL in current crawl.",
            )
        self._attempted_urls.add(url)

        # 1. Always attempt safe static recovery first (zero JS, zero network)
        static_res = attempt_static_content_recovery(
            raw_html or "",
            url=url,
            http_status=http_status,
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
        )
        if static_res.recovery_succeeded:
            return static_res

        # 2. Optional bounded local browser rendering (strictly gated by policy & security)
        avail = get_local_browser_rendering_availability(self.policy)
        if not avail.can_render:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=f"{static_res.recovery_failure_reason} Rendering unavailable: {avail.blocker_reason}",
                network_request_count=0,
            )

        # Enforce explicit per-crawl caps
        if self.rendered_pages_used >= self.policy.max_rendered_pages_per_crawl:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=(
                    f"Rendering page limit reached ({self.policy.max_rendered_pages_per_crawl} pages/crawl)."
                ),
            )
        if self.total_rendering_seconds_used >= self.policy.total_rendering_runtime_seconds:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=(
                    f"Total rendering runtime limit reached ({self.policy.total_rendering_runtime_seconds}s)."
                ),
            )
        if self.total_browser_requests_used >= self.policy.max_browser_network_requests:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="none",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=(
                    f"Browser network request budget reached ({self.policy.max_browser_network_requests} requests)."
                ),
            )

        # Validate initial document URL against authorized domain + SSRF before invoking adapter
        ok_req, req_err = validate_browser_network_request(
            url, authorized_domain, resource_type="document", validate_dns=not self.browser_adapter.is_mocked
        )
        if not ok_req:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="local_browser_rendering",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=req_err,
                is_mocked_renderer=self.browser_adapter.is_mocked,
            )

        t0 = self.clock()
        self.rendered_pages_used += 1
        rendered_html, req_count, render_err = self.browser_adapter.render_url(
            url,
            authorized_domain=authorized_domain,
            policy=self.policy,
            request_validator=validate_browser_network_request,
        )
        elapsed = max(0.0, self.clock() - t0)
        self.total_rendering_seconds_used += elapsed
        self.total_browser_requests_used += max(0, int(req_count or 0))

        if render_err or not rendered_html:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="local_browser_rendering",
                recovery_succeeded=False,
                recovery_quality=original_extraction_quality,
                recovery_failure_reason=render_err or "Renderer returned empty HTML.",
                network_request_count=max(0, int(req_count or 0)),
                is_mocked_renderer=self.browser_adapter.is_mocked,
            )

        bounded_html = rendered_html[: self.policy.max_rendered_output_chars]
        rep = extract_html_content_with_quality(bounded_html, url=url, http_status=http_status)
        if rep.quality_status == ExtractionQualityStatus.CONTENT_VALID:
            return ContentRecoveryResult(
                original_retrieval_status=original_retrieval_status,
                original_extraction_quality=original_extraction_quality,
                recovery_method="local_browser_rendering",
                recovery_succeeded=True,
                recovered_text=rep.extracted_body_text,
                recovery_quality=rep.quality_status.value,
                content_fingerprint=rep.body_content_sha256,
                network_request_count=max(0, int(req_count or 0)),
                is_mocked_renderer=self.browser_adapter.is_mocked,
            )

        return ContentRecoveryResult(
            original_retrieval_status=original_retrieval_status,
            original_extraction_quality=original_extraction_quality,
            recovery_method="local_browser_rendering",
            recovery_succeeded=False,
            recovery_quality=rep.quality_status.value,
            recovery_failure_reason=f"Rendered DOM still classified as {rep.quality_status.value}.",
            network_request_count=max(0, int(req_count or 0)),
            is_mocked_renderer=self.browser_adapter.is_mocked,
        )
