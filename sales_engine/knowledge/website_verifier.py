from __future__ import annotations

import hashlib
import ipaddress
import json
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Literal, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel, Field

APPROVED_PYBIM_HOSTS = frozenset({
    "www.pybim.com",
    "pybim.com",
    "www.pybim.it",
    "pybim.it",
})

DEFAULT_LIVE_SERVICE_URLS: Dict[str, str] = {
    "en": "https://www.pybim.com/en/services",
    "it": "https://www.pybim.it/it/services",
    "de": "https://www.pybim.com/de/services",
}

MAX_WEBSITE_RESPONSE_BYTES = 1_500_000
DEFAULT_WEBSITE_TIMEOUT_SECONDS = 15.0
MAX_REDIRECT_HOPS = 3

WebsiteStatus = Literal[
    "verified",
    "not_modified",
    "http_error",
    "network_error",
    "unsafe_url",
    "unsafe_redirect",
    "size_limit_exceeded",
    "parse_limited",
]


class WebsiteVerificationRecord(BaseModel):
    language: str
    requested_url: str
    final_url: Optional[str] = None
    http_status: Optional[int] = None
    content_fingerprint: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    observed_service_claims: List[str] = Field(default_factory=list)
    verified_at: str
    retrieval_status: WebsiteStatus
    source_conflicts: List[str] = Field(default_factory=list)
    retrieval_limitations: List[str] = Field(default_factory=list)


class LiveWebsiteVerificationReport(BaseModel):
    verified_at: str
    overall_status: Literal["complete", "partial", "unavailable"]
    pages: Dict[str, WebsiteVerificationRecord] = Field(default_factory=dict)
    limitations: List[str] = Field(default_factory=list)


def validate_approved_pybim_url(url: str) -> None:
    """
    Strictly allow only HTTPS URLs on approved pyBIM domains.
    Rejects HTTP downgrade, embedded credentials, private/loopback IPs, and external hosts.
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted for pyBIM verification: '{url}'")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are prohibited.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Missing hostname.")
    try:
        ip = ipaddress.ip_address(host)
        raise ValueError(f"IP literal hosts are prohibited: '{ip}'")
    except ValueError as exc:
        if "IP literal hosts" in str(exc):
            raise
    if host not in APPROVED_PYBIM_HOSTS:
        raise ValueError(f"Host '{host}' is not in approved pyBIM domain allowlist.")


class _SafeServiceClaimHTMLParser(HTMLParser):
    """
    Read-only HTML extractor for headings (h1-h4), service cards, and JSON-LD Service nodes.
    Never executes scripts or follows links.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_heading = False
        self._in_jsonld = False
        self._skip_depth = 0
        self._buf: List[str] = []
        self._jsonld_buf: List[str] = []
        self.claims: List[str] = []
        self.jsonld_blocks: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "script":
            if attr_map.get("type", "").lower() == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_buf = []
            else:
                self._skip_depth += 1
            return
        if t == "style":
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in ("h1", "h2", "h3", "h4"):
            self._in_heading = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script":
            if self._in_jsonld:
                self._in_jsonld = False
                self.jsonld_blocks.append("".join(self._jsonld_buf).strip())
                self._jsonld_buf = []
            elif self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t == "style" and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t in ("h1", "h2", "h3", "h4") and self._in_heading:
            self._in_heading = False
            txt = " ".join("".join(self._buf).split()).strip()
            if txt and len(txt) >= 3:
                self.claims.append(txt)
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._jsonld_buf.append(data)
        elif self._in_heading and self._skip_depth == 0:
            self._buf.append(data)


def extract_live_service_claims(html_text: str) -> Tuple[List[str], List[str]]:
    """Extract normalized observed service headings and JSON-LD service names safely."""
    parser = _SafeServiceClaimHTMLParser()
    parser.feed(html_text)
    seen: Set[str] = set()
    claims: List[str] = []
    limitations: List[str] = []

    for c in parser.claims:
        key = c.lower()
        if key not in seen:
            seen.add(key)
            claims.append(c)

    for raw_ld in parser.jsonld_blocks:
        if not raw_ld:
            continue
        try:
            obj = json.loads(raw_ld)
        except Exception:
            limitations.append("Skipped malformed JSON-LD block.")
            continue
        nodes = obj if isinstance(obj, list) else [obj]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph") if isinstance(node.get("@graph"), list) else [node]
            for g in graph:
                if not isinstance(g, dict):
                    continue
                name = str(g.get("name") or "").strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    claims.append(name)

    if not claims:
        limitations.append("No parseable service headings or JSON-LD claims observed (possible client-rendered content).")
    return claims, limitations


class PybimWebsiteVerifier:
    """
    Bounded read-only live website verification adapter for pyBIM EN/IT/DE service pages.
    - Strictly validates target URLs and every redirect hop against approved pyBIM domains.
    - Enforces bounded timeouts, response size limits, and conditional HTTP headers.
    - Never crawls the full website, never uses Gemini/Brave, and never infers service
      removal from failed requests or unparseable HTML.
    """

    def __init__(
        self,
        *,
        urls: Optional[Dict[str, str]] = None,
        timeout_seconds: float = DEFAULT_WEBSITE_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_WEBSITE_RESPONSE_BYTES,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.urls = dict(urls or DEFAULT_LIVE_SERVICE_URLS)
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self._transport = transport

    def _make_client(self) -> httpx.Client:
        kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds, connect=10.0),
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def verify_page(
        self,
        language: str,
        url: str,
        *,
        cached_record: Optional[WebsiteVerificationRecord] = None,
    ) -> WebsiteVerificationRecord:
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            validate_approved_pybim_url(url)
        except ValueError as exc:
            return WebsiteVerificationRecord(
                language=language,
                requested_url=url,
                verified_at=now_iso,
                retrieval_status="unsafe_url",
                retrieval_limitations=[str(exc)],
            )

        headers = {"User-Agent": "SalesAI-KnowledgeVerifier/1.0"}
        if cached_record:
            if cached_record.etag:
                headers["If-None-Match"] = cached_record.etag
            if cached_record.last_modified:
                headers["If-Modified-Since"] = cached_record.last_modified

        current_url = url
        with self._make_client() as client:
            for hop in range(MAX_REDIRECT_HOPS + 1):
                try:
                    resp = client.get(current_url, headers=headers)
                except Exception as exc:
                    return WebsiteVerificationRecord(
                        language=language,
                        requested_url=url,
                        final_url=current_url,
                        verified_at=now_iso,
                        retrieval_status="network_error",
                        retrieval_limitations=[f"Network error: {type(exc).__name__}"],
                    )

                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location") or resp.headers.get("Location")
                    if not loc or hop >= MAX_REDIRECT_HOPS:
                        return WebsiteVerificationRecord(
                            language=language,
                            requested_url=url,
                            final_url=current_url,
                            http_status=resp.status_code,
                            verified_at=now_iso,
                            retrieval_status="unsafe_redirect",
                            retrieval_limitations=["Redirect missing Location or exceeded hop limit."],
                        )
                    next_url = urljoin(current_url, loc.strip())
                    try:
                        validate_approved_pybim_url(next_url)
                    except ValueError as exc:
                        return WebsiteVerificationRecord(
                            language=language,
                            requested_url=url,
                            final_url=next_url,
                            http_status=resp.status_code,
                            verified_at=now_iso,
                            retrieval_status="unsafe_redirect",
                            retrieval_limitations=[f"Blocked redirect target: {exc}"],
                        )
                    current_url = next_url
                    continue

                if resp.status_code == 304 and cached_record is not None:
                    return cached_record.model_copy(
                        update={
                            "final_url": current_url,
                            "http_status": 304,
                            "verified_at": now_iso,
                            "retrieval_status": "not_modified",
                        }
                    )

                if resp.status_code != 200:
                    return WebsiteVerificationRecord(
                        language=language,
                        requested_url=url,
                        final_url=current_url,
                        http_status=resp.status_code,
                        verified_at=now_iso,
                        retrieval_status="http_error",
                        retrieval_limitations=[f"HTTP {resp.status_code} received; cannot verify live publication."],
                    )

                if len(resp.content) > self.max_response_bytes:
                    return WebsiteVerificationRecord(
                        language=language,
                        requested_url=url,
                        final_url=current_url,
                        http_status=resp.status_code,
                        verified_at=now_iso,
                        retrieval_status="size_limit_exceeded",
                        retrieval_limitations=[f"Page exceeded size limit ({self.max_response_bytes} bytes)."],
                    )

                fp = hashlib.sha256(resp.content).hexdigest()
                html_text = resp.content.decode("utf-8", errors="replace")
                claims, lims = extract_live_service_claims(html_text)
                status: WebsiteStatus = "verified" if claims else "parse_limited"
                return WebsiteVerificationRecord(
                    language=language,
                    requested_url=url,
                    final_url=current_url,
                    http_status=200,
                    content_fingerprint=fp,
                    etag=resp.headers.get("etag") or resp.headers.get("ETag"),
                    last_modified=resp.headers.get("last-modified") or resp.headers.get("Last-Modified"),
                    observed_service_claims=claims,
                    verified_at=now_iso,
                    retrieval_status=status,
                    retrieval_limitations=lims,
                )

        return WebsiteVerificationRecord(
            language=language,
            requested_url=url,
            final_url=current_url,
            verified_at=now_iso,
            retrieval_status="unsafe_redirect",
            retrieval_limitations=["Redirect loop aborted."],
        )

    def verify_all(
        self,
        *,
        cached_pages: Optional[Dict[str, WebsiteVerificationRecord]] = None,
    ) -> LiveWebsiteVerificationReport:
        now_iso = datetime.now(timezone.utc).isoformat()
        cached_pages = cached_pages or {}
        pages: Dict[str, WebsiteVerificationRecord] = {}
        limitations: List[str] = []

        for lang, url in self.urls.items():
            rec = self.verify_page(lang, url, cached_record=cached_pages.get(lang))
            pages[lang] = rec
            if rec.retrieval_limitations:
                limitations.extend(f"[{lang}] {m}" for m in rec.retrieval_limitations)

        ok_cnt = sum(1 for p in pages.values() if p.retrieval_status in ("verified", "not_modified"))
        if ok_cnt == len(self.urls) and ok_cnt > 0:
            overall: Literal["complete", "partial", "unavailable"] = "complete"
        elif ok_cnt > 0:
            overall = "partial"
        else:
            overall = "unavailable"

        return LiveWebsiteVerificationReport(
            verified_at=now_iso,
            overall_status=overall,
            pages=pages,
            limitations=limitations,
        )
