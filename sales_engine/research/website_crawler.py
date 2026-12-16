"""
sales_engine/research/website_crawler.py
Comprehensive, budget-governed website crawler for SalesAI Research Pipeline V2.1.
P0/P1 Hardening Features:
- Independent newly-fetched crawl budget separated from prior hydrated pages.
- Resumable crawling preserves all previously stored pages, avoids re-fetching, and reconstructs queue.
- Reconstructible frontier tracking (pending URLs, discovered inventory, remaining queue).
- Strict in-scope domain redirect handler (SafeDomainRedirectHandler) verifying scheme, IP, and domain match.
- Robots.txt parsing with explicit failure policy, crawl-delay enforcement, and visible diagnostics.
- Multi-dimensional limits: page budget, depth limit, time limit, byte budget, and discovery inventory cap.
- Accurate completion status: never claims complete when frontier queue remains unexhausted.
- Zero LLM calls during crawling.
"""

from __future__ import annotations

import collections
import dataclasses
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple, Any

from bs4 import BeautifulSoup

from sales_engine.candidates.candidate_store import canonicalize_domain
from sales_engine.research.lead_researcher import (
    validate_public_url,
    SSRFValidationError,
    SafeRedirectHandler,
)
from sales_engine.research.company_research_service import PageFetchResult
from sales_engine.research.research_store import (
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)
from sales_engine.research.page_classifier import (
    PageCategory,
    PageClassification,
    classify_page,
)
from sales_engine.research.content_extraction import (
    ExtractionQualityStatus,
    NON_ELIGIBLE_QUALITY_STATES,
    assess_page_evidence_quality,
    extract_html_content_with_quality,
)
from sales_engine.research.crawl_frontier import (
    CrawlFrontierEntry,
    FrontierState,
    RetrievalErrorClass,
    acquire_crawl_lock,
    classify_retrieval_failure,
    is_retry_window_elapsed,
    release_crawl_lock,
    sanitize_diagnostic_message,
)
from sales_engine.research.domain_migration import (
    classify_redirect_relationship,
    is_authorized_crawl_host,
    strip_www_prefix,
)
from sales_engine.research.content_recovery import (
    BoundedContentRecoveryService,
    BrowserRenderingPolicy,
    RECOVERABLE_QUALITY_STATES,
    get_local_browser_rendering_availability,
)
from sales_engine.research.multilingual_prioritizer import (
    FrozenCrawlIntelligenceContext,
    _GEO_SERVICE_SLUG_RE,
    resolve_frozen_crawl_context,
    score_frontier_url_intelligently,
)

logger = logging.getLogger(__name__)

# Section relevance patterns for priority scoring
SECTION_PATTERNS = {
    "contacts": [
        r"contatt", r"contact", r"recapit", r"dove-siamo", r"sede", r"reach-us",
        r"contatti\.html?", r"contact-us"
    ],
    "about": [
        r"chi-siamo", r"about", r"profilo", r"storia", r"azienda", r"company",
        r"chi_siamo", r"chi siamo", r"team", r"chi-siamo\.html?"
    ],
    "services": [
        r"serviz", r"service", r"attivita", r"competenze", r"attivita-e-servizi",
        r"what-we-do", r"capabilities"
    ],
    "projects": [
        r"progett", r"project", r"portfolio", r"opere", r"realizzazion", r"case-stud",
        r"lavori"
    ],
    "bim": [
        r"bim", r"building-information", r"digital-twin", r"computational-design",
        r"revit", r"ifc"
    ],
    "careers": [
        r"carrier", r"career", r"lavora-con-noi", r"job", r"posizioni-aperte",
        r"lavoraconnoi", r"opportunita", r"hiring"
    ],
    "legal": [
        r"legal", r"privacy", r"note-legali", r"termini", r"imprint", r"impressum",
        r"policy", r"dati-societari"
    ],
}

DISALLOWED_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico", ".tiff",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".webm",
    ".zip", ".tar", ".gz", ".rar", ".7z",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".exe", ".dmg", ".iso", ".bin", ".css", ".js"
)


class SafeDomainRedirectHandler(SafeRedirectHandler):
    """
    Enhanced redirect handler that enforces:
    1. Base SafeRedirectHandler SSRF, loop, port, credential, and IP safety checks.
    2. Strict registrable-domain + authorized host boundary enforcement (no naive suffix matching).
    3. Records valid public cross-domain redirects for operator review without auto-expanding scope.
    """
    def __init__(self, authorized_domain: str, max_redirects: int = 3):
        super().__init__(max_redirects=max_redirects)
        self.authorized_domain = strip_www_prefix(authorized_domain) or canonicalize_domain(authorized_domain)
        self.observed_cross_domain_redirect: Optional[Dict[str, Any]] = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig_url = req.get_full_url()
        resolved_url = urllib.parse.urljoin(orig_url, newurl)

        # 1. Check relationship using safe registrable-domain comparison
        rel = classify_redirect_relationship(orig_url, resolved_url, self.authorized_domain, validate_network=False)
        if rel["classification"] == "SECURITY_BLOCKED":
            raise SSRFValidationError(f"Unsafe redirect blocked: {rel['reason']}")

        if rel["classification"] == "CROSS_DOMAIN":
            # Revalidate network/SSRF safety before even recording as a migration candidate;
            # security-blocked destinations (private IP, metadata, etc.) NEVER become proposals!
            validate_public_url(resolved_url)
            self.observed_cross_domain_redirect = {
                "source_url": orig_url,
                "target_url": resolved_url,
                "target_domain": strip_www_prefix(resolved_url),
                "http_status": int(code) if code else None,
            }
            raise SSRFValidationError(
                f"Cross-domain redirect blocked: '{resolved_url}' leaves authorized scope '{self.authorized_domain}'."
            )

        # 2. Same authorized domain: enforce full SSRF + redirect loop + hop validation
        validate_public_url(resolved_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass
class CrawlBudget:
    """Configurable boundaries and limits for website crawling."""
    max_pages: int = 20
    max_depth: int = 3
    per_page_timeout_seconds: float = 10.0
    total_timeout_seconds: float = 60.0
    max_page_bytes: int = 250_000
    max_total_bytes: int = 10_000_000
    max_discovered_urls: int = 1000
    crawl_delay_seconds: float = 0.0
    max_http_attempts: int = 0
    max_retries_per_url: int = 3


# Operator-selectable crawl profiles
CRAWL_PROFILES: Dict[str, CrawlBudget] = {
    "quick": CrawlBudget(max_pages=10, max_depth=2, total_timeout_seconds=45.0),
    "standard": CrawlBudget(max_pages=20, max_depth=3, total_timeout_seconds=90.0),
    "deep": CrawlBudget(max_pages=50, max_depth=4, total_timeout_seconds=180.0),
    "extended": CrawlBudget(max_pages=100, max_depth=5, total_timeout_seconds=300.0),
}


def get_crawl_budget_for_profile(profile_name: Optional[str] = "standard", max_pages_override: Optional[int] = None) -> CrawlBudget:
    """Returns a CrawlBudget instance configured for the specified profile."""
    p_name = (profile_name or "standard").lower().strip()
    base = CRAWL_PROFILES.get(p_name, CRAWL_PROFILES["standard"])
    budget = CrawlBudget(
        max_pages=max_pages_override if (max_pages_override and max_pages_override > 0) else base.max_pages,
        max_depth=base.max_depth,
        per_page_timeout_seconds=base.per_page_timeout_seconds,
        total_timeout_seconds=base.total_timeout_seconds,
        max_page_bytes=base.max_page_bytes,
        max_total_bytes=base.max_total_bytes,
        max_discovered_urls=base.max_discovered_urls,
        crawl_delay_seconds=base.crawl_delay_seconds,
    )
    return budget


@dataclass
class CrawlSummary:
    """Outcome report for a crawl execution."""
    snapshot_id: str
    status: str  # "complete", "partial", "failed", "blocked"
    pages_discovered: int
    pages_attempted: int
    pages_succeeded: int
    pages_failed: int
    total_bytes_downloaded: int
    duration_seconds: float
    started_at: str
    completed_at: str
    content_checksum: str
    diagnostic_info: Optional[str] = None
    page_evidences: List[PageEvidence] = field(default_factory=list)
    previous_pages_count: int = 0
    newly_fetched_count: int = 0
    remaining_urls_count: int = 0
    robots_status: str = "ok"
    continuation_status: str = "completed"
    parent_snapshot_id: Optional[str] = None
    usable_content_count: int = 0
    retry_eligible_failures_count: int = 0
    terminal_failures_count: int = 0
    incomplete_extraction_count: int = 0
    legacy_limitation_note: Optional[str] = None
    observed_migration_proposal: Optional[Dict[str, Any]] = None
    recovery_attempted_count: int = 0
    recovery_succeeded_count: int = 0
    rendering_availability: Optional[Dict[str, Any]] = None
    knowledge_provenance: Optional[Dict[str, Any]] = None
    rejected_urls_count: int = 0
    rejected_urls_reasons: Dict[str, str] = field(default_factory=dict)


_TEMPLATE_EXPR_RE = re.compile(
    r"(?:\{\{|\}\}|\{%|%\}|\$\{[^}]*\}|<%|%>|%7b%7b|%7d%7d|%24%7b|\[%|\[\s*ng-|v-bind:)",
    re.IGNORECASE,
)
_NON_NAVIGABLE_SCHEMES = (
    "javascript:",
    "mailto:",
    "tel:",
    "data:",
    "blob:",
    "about:",
    "sms:",
    "fax:",
    "callto:",
    "urn:",
    "file:",
    "vbscript:",
)
_CONTROL_OR_UNENCODED_SPACE_RE = re.compile(r"[\x00-\x20\x7f<>\"`\\^{}|]")


def validate_and_normalize_crawl_url(
    url: str,
    base_domain: str,
    *,
    raw_href: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Validate and normalize a candidate crawl URL before it enters the crawl queue.
    Returns (normalized_url, None) on success, or (None, rejection_reason) on rejection.

    Rejects:
    - Empty, fragment-only (#...), or non-navigable URI schemes (javascript:, mailto:, tel:, data:, etc.)
    - Unresolved template expressions ({{ n.href }}, {% ... %}, ${...}, <%...%>, %7B%7B)
    - Control characters, raw whitespace, or illegal template/angle-bracket chars in URL
    - Malformed URLs or non-authorized domains
    - Disallowed binary/asset extensions and trap paths
    """
    raw_check = (raw_href if raw_href is not None else url) or ""
    raw_stripped = raw_check.strip()
    if not raw_stripped:
        return None, "empty_url"
    if raw_stripped.startswith("#"):
        return None, "fragment_only_link"
    raw_low = raw_stripped.lower()
    if any(raw_low.startswith(sc) for sc in _NON_NAVIGABLE_SCHEMES):
        return None, "non_navigable_scheme"
    if _TEMPLATE_EXPR_RE.search(raw_stripped):
        return None, "unresolved_template_expression"

    if not url or not url.strip():
        return None, "empty_url"
    cleaned = url.strip()
    if _TEMPLATE_EXPR_RE.search(cleaned):
        return None, "unresolved_template_expression"
    if any(cleaned.lower().startswith(sc) for sc in _NON_NAVIGABLE_SCHEMES):
        return None, "non_navigable_scheme"

    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif not cleaned.startswith("http://") and not cleaned.startswith("https://"):
        return None, "invalid_scheme"

    # Reject raw control chars, spaces, curly braces, angle brackets, backticks anywhere in URL
    if _CONTROL_OR_UNENCODED_SPACE_RE.search(cleaned):
        return None, "malformed_url_illegal_characters"

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except Exception:
        return None, "malformed_url_parse_error"

    if parsed.scheme.lower() not in ("http", "https"):
        return None, "invalid_scheme"
    if parsed.username or parsed.password:
        return None, "embedded_credentials_disallowed"

    host = (parsed.hostname or "").lower()
    if not host or "." not in host:
        return None, "malformed_hostname"
    clean_base = strip_www_prefix(base_domain) or canonicalize_domain(base_domain)
    # Safe registrable-domain + authorized host boundary check (no naive suffix matching)
    if not is_authorized_crawl_host(host, clean_base):
        return None, "out_of_scope_domain"

    path = parsed.path or "/"
    decoded_path = urllib.parse.unquote(path)
    if _TEMPLATE_EXPR_RE.search(decoded_path) or _TEMPLATE_EXPR_RE.search(urllib.parse.unquote(parsed.query or "")):
        return None, "unresolved_template_expression"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path):
        return None, "control_characters_in_path"

    lower_path = path.lower()
    if any(lower_path.endswith(ext) for ext in DISALLOWED_EXTENSIONS):
        return None, "disallowed_file_extension"

    # Filter out common infinite traps or asset paths
    if any(p in lower_path for p in ("/wp-json/", "/xmlrpc.php", "/cdn-cgi/", "/feed/", "/rss/")):
        return None, "crawler_trap_path"

    # Strip query parameters that are tracking or session tokens
    query_parts = []
    if parsed.query:
        for qp in parsed.query.split("&"):
            if not qp:
                continue
            k = qp.split("=")[0].lower()
            if k.startswith("utm_") or k in ("ref", "fbclid", "gclid", "session_id", "lang_switch"):
                continue
            query_parts.append(qp)

    new_query = "&".join(query_parts)
    rebuilt = urllib.parse.urlunsplit((parsed.scheme.lower(), host, path, new_query, ""))
    return rebuilt, None


def normalize_url(url: str, base_domain: str) -> Optional[str]:
    """
    Normalizes a candidate URL:
    - Rejects unresolved template expressions, JS placeholders, fragment-only, and malformed URLs.
    - Strips fragment (#...) and trailing whitespace.
    - Strips tracking/session query parameters (utm_*, ref, etc.).
    - Ensures scheme is http or https.
    - Disallows non-web extensions (images, documents, archives).
    - Ensures exact same-site domain or subdomain match.
    """
    rebuilt, _ = validate_and_normalize_crawl_url(url, base_domain)
    return rebuilt


def classify_page_type(
    url: str,
    anchor_text: Optional[str] = None,
    title: Optional[str] = None,
    cleaned_text: Optional[str] = None,
    headings: Optional[List[str]] = None,
) -> str:
    """Classifies a URL into a high-level page type using deterministic PageClassifier."""
    classification = classify_page(
        url=url,
        title=title,
        cleaned_text=cleaned_text,
        anchor_text=anchor_text,
        headings=headings,
    )
    # If the classifier identified a category, return its value
    return classification.category.value


def score_page_priority(url: str, page_type: str, depth: int) -> int:
    """Computes a frontier priority score (higher = fetched first)."""
    pt_upper = (page_type or "OTHER").upper()
    base_scores = {
        "SERVICES": 95,
        "ABOUT_COMPANY": 90,
        "CONTACT": 90,
        "BIM_CAPABILITIES": 85,
        "PROJECTS": 70,
        "TEAM": 60,
        "CAREERS": 55,
        "LEGAL": 50,
        "OTHER": 40,
        # Backward compatibility with legacy lower-case names
        "HOME": 100,
        "CONTACTS": 90,
        "ABOUT": 90,
        "BIM": 85,
        "GENERAL": 40,
    }
    score = base_scores.get(pt_upper, 40)
    score -= (depth * 10)
    return max(1, score)


class WebsiteCrawlerV2:
    """
    High-integrity website crawler implementing budget boundaries, resumable crawling,
    and structured evidence persistence.
    """

    def __init__(
        self,
        snapshot_store: Optional[ResearchSnapshotStore] = None,
        budget: Optional[CrawlBudget] = None,
        browser_adapter: Optional[Any] = None,
        domain_migration_store: Optional[Any] = None,
        rendering_policy: Optional[BrowserRenderingPolicy] = None,
        knowledge_coordinator: Optional[Any] = None,
    ):
        self.snapshot_store = snapshot_store or ResearchSnapshotStore()
        self.budget = budget or CrawlBudget()
        self.browser_adapter = browser_adapter
        self.domain_migration_store = domain_migration_store
        self.rendering_policy = rendering_policy or BrowserRenderingPolicy()
        self.knowledge_coordinator = knowledge_coordinator

    def crawl_website(
        self,
        candidate_id: str,
        canonical_domain: str,
        company_name: str,
        resume_snapshot_id: Optional[str] = None,
        knowledge_context: Optional[Any] = None,
        knowledge_session: Optional[Any] = None,
        clock_fn: Optional[Any] = None,
    ) -> CrawlSummary:
        """
        Executes complete or bounded crawl of the company's verified domain with
        durable frontier persistence, conservative retry/terminal failure policy,
        snapshot lineage safety, multilingual vocabulary prioritization, bounded
        content recovery, and per-candidate concurrency protection.
        Zero LLM calls during crawling.
        """
        clock = clock_fn or time.time
        resolved_auth_domain = (
            self.domain_migration_store.get_authorized_crawl_domain(candidate_id, canonical_domain)
            if self.domain_migration_store is not None
            else None
        )
        clean_domain = resolved_auth_domain or canonicalize_domain(canonical_domain)

        # Resolve ONE frozen Knowledge + Vocabulary context per crawl execution (PHASE-02B-04)
        self._intelligence_ctx = resolve_frozen_crawl_context(
            knowledge_session=knowledge_session,
            knowledge_coordinator=self.knowledge_coordinator,
            knowledge_context=knowledge_context,
        )
        self._last_knowledge_provenance = dict(self._intelligence_ctx.provenance)
        start_time = clock()
        start_iso = datetime.now(timezone.utc).isoformat()

        if not acquire_crawl_lock(candidate_id):
            return CrawlSummary(
                snapshot_id=resume_snapshot_id or "",
                status="blocked",
                continuation_status="concurrent_busy",
                parent_snapshot_id=resume_snapshot_id,
                pages_discovered=0,
                pages_attempted=0,
                pages_succeeded=0,
                pages_failed=0,
                total_bytes_downloaded=0,
                duration_seconds=max(0.0, clock() - start_time),
                started_at=start_iso,
                completed_at=datetime.now(timezone.utc).isoformat(),
                content_checksum="",
                diagnostic_info="Another crawl or Continue Crawl execution is already active for this candidate.",
            )

        try:
            return self._crawl_website_locked(
                candidate_id=candidate_id,
                clean_domain=clean_domain,
                company_name=company_name,
                resume_snapshot_id=resume_snapshot_id,
                start_time=start_time,
                start_iso=start_iso,
                clock=clock,
            )
        finally:
            release_crawl_lock(candidate_id)

    def _crawl_website_locked(
        self,
        *,
        candidate_id: str,
        clean_domain: str,
        company_name: str,
        resume_snapshot_id: Optional[str],
        start_time: float,
        start_iso: str,
        clock: Any,
    ) -> CrawlSummary:
        has_durable_frontier = bool(
            self.snapshot_store and hasattr(self.snapshot_store, "list_frontier_entries")
        )

        # Reclaim any stale interrupted runs from prior process crash/restart
        if has_durable_frontier:
            try:
                self.snapshot_store.reclaim_interrupted_crawl_runs(candidate_id, now_ts=clock())
            except Exception as e:
                logger.warning(f"Failed reclaiming stale crawl runs for {candidate_id}: {e}")

        home_url = f"https://{clean_domain}"
        try:
            validate_public_url(home_url)
        except SSRFValidationError as e:
            logger.warning(f"Crawl aborted: SSRF validation failed for {home_url}: {e}")
            return CrawlSummary(
                snapshot_id="",
                status="blocked",
                continuation_status="blocked",
                parent_snapshot_id=resume_snapshot_id,
                pages_discovered=0,
                pages_attempted=0,
                pages_succeeded=0,
                pages_failed=1,
                total_bytes_downloaded=0,
                duration_seconds=max(0.0, clock() - start_time),
                started_at=start_iso,
                completed_at=datetime.now(timezone.utc).isoformat(),
                content_checksum="",
                diagnostic_info=f"SSRF validation blocked domain: {e}",
            )

        # Validate resume snapshot ownership & existence BEFORE any network or DB mutation
        prior_snap: Optional[ResearchSnapshot] = None
        page_evidences: List[PageEvidence] = []
        previous_pages_count = 0
        next_ev_seq = 1
        legacy_limitation_note: Optional[str] = None

        if resume_snapshot_id:
            if not self.snapshot_store:
                return CrawlSummary(
                    snapshot_id="",
                    status="failed",
                    continuation_status="snapshot_missing",
                    parent_snapshot_id=resume_snapshot_id,
                    pages_discovered=0,
                    pages_attempted=0,
                    pages_succeeded=0,
                    pages_failed=0,
                    total_bytes_downloaded=0,
                    duration_seconds=max(0.0, clock() - start_time),
                    started_at=start_iso,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    content_checksum="",
                    diagnostic_info=f"Snapshot store unavailable for resume_snapshot_id={resume_snapshot_id}.",
                )
            prior_snap = self.snapshot_store.get_snapshot_by_id(resume_snapshot_id)
            if not prior_snap:
                return CrawlSummary(
                    snapshot_id="",
                    status="failed",
                    continuation_status="snapshot_missing",
                    parent_snapshot_id=resume_snapshot_id,
                    pages_discovered=0,
                    pages_attempted=0,
                    pages_succeeded=0,
                    pages_failed=0,
                    total_bytes_downloaded=0,
                    duration_seconds=max(0.0, clock() - start_time),
                    started_at=start_iso,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    content_checksum="",
                    diagnostic_info=f"Resume snapshot '{resume_snapshot_id}' not found; active state preserved.",
                )
            if prior_snap.candidate_id != candidate_id:
                return CrawlSummary(
                    snapshot_id="",
                    status="blocked",
                    continuation_status="snapshot_mismatch",
                    parent_snapshot_id=resume_snapshot_id,
                    pages_discovered=0,
                    pages_attempted=0,
                    pages_succeeded=0,
                    pages_failed=0,
                    total_bytes_downloaded=0,
                    duration_seconds=max(0.0, clock() - start_time),
                    started_at=start_iso,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    content_checksum="",
                    diagnostic_info=(
                        f"Snapshot '{resume_snapshot_id}' belongs to '{prior_snap.candidate_id}', "
                        f"not '{candidate_id}'. Cross-candidate continuation rejected."
                    ),
                )

            # Rehydrate prior FETCH_SUCCESS pages and compute strictly unique next EV sequence
            max_existing_ev = 0
            for prev_p in (prior_snap.pages or []):
                m_ev = re.match(r"^EV_(\d+)$", str(prev_p.evidence_id or ""))
                if m_ev:
                    max_existing_ev = max(max_existing_ev, int(m_ev.group(1)))
                if prev_p.retrieval_status == "FETCH_SUCCESS":
                    page_evidences.append(prev_p)
                    previous_pages_count += 1
            next_ev_seq = max(max_existing_ev, len(page_evidences)) + 1

        # 1. Parse robots.txt
        r_res = self._fetch_robots_txt(clean_domain)
        if isinstance(r_res, tuple) and len(r_res) == 2:
            rp, robots_diag = r_res
        else:
            rp, robots_diag = r_res, "Default allow"

        # 2. Discover URLs from sitemap.xml
        sitemap_urls = self._discover_sitemap_urls(clean_domain)

        # 3. Hydrate or reconstruct durable crawl frontier
        frontier_by_url: Dict[str, CrawlFrontierEntry] = {}
        if has_durable_frontier:
            for fe in self.snapshot_store.list_frontier_entries(candidate_id, clean_domain):
                frontier_by_url[fe.normalized_url] = fe
                # Preserve existing frozen context provenance across Resume
                if fe.frozen_context_json and isinstance(fe.frozen_context_json, dict) and not self._intelligence_ctx.provenance.get("snapshot_id"):
                    self._intelligence_ctx.provenance.update(fe.frozen_context_json)
                    self._last_knowledge_provenance = dict(self._intelligence_ctx.provenance)

        frozen_ctx = self._last_knowledge_provenance
        new_seed_entries: List[CrawlFrontierEntry] = []

        def _missing_categories_now() -> Set[str]:
            seen_cats = {(pe.page_type or "").upper() for pe in page_evidences if pe.retrieval_status == "FETCH_SUCCESS"}
            return {"SERVICES", "ABOUT_COMPANY", "CONTACT", "PROJECTS", "BIM_CAPABILITIES"} - seen_cats

        def _geo_service_count_now() -> int:
            return sum(1 for u in frontier_by_url if _GEO_SERVICE_SLUG_RE.search(urllib.parse.urlsplit(u).path or ""))

        def _intelligent_score(
            u: str,
            pt: str,
            d: int,
            anchor: Optional[str] = None,
            parent_u: Optional[str] = None,
        ) -> int:
            sc, _ = score_frontier_url_intelligently(
                url=u,
                page_type=pt,
                depth=d,
                intelligence_ctx=self._intelligence_ctx,
                anchor_text=anchor,
                parent_url=parent_u,
                missing_categories=_missing_categories_now(),
                existing_geo_service_count=_geo_service_count_now(),
            )
            return sc

        # Legacy snapshot fallback reconstruction when durable frontier has no prior rows
        if prior_snap and prior_snap.pages and not frontier_by_url:
            reconstructed_links = 0
            for prev_p in prior_snap.pages:
                p_norm = normalize_url(prev_p.resolved_url or prev_p.requested_url, clean_domain)
                if p_norm and p_norm not in frontier_by_url:
                    if prev_p.retrieval_status == "FETCH_SUCCESS":
                        q = assess_page_evidence_quality(prev_p)
                        f_state = (
                            FrontierState.RETRIEVED.value
                            if q.get("is_ai_eligible")
                            else FrontierState.INCOMPLETE_EXTRACTION.value
                        )
                        fe = CrawlFrontierEntry(
                            candidate_id=candidate_id,
                            authorized_domain=clean_domain,
                            normalized_url=p_norm,
                            original_url=prev_p.requested_url or prev_p.resolved_url,
                            discovery_source="legacy_reconstruct",
                            depth=0 if p_norm.rstrip("/") == home_url.rstrip("/") else 1,
                            page_type=prev_p.page_type or "OTHER",
                            priority_score=score_page_priority(p_norm, prev_p.page_type or "OTHER", 1),
                            frontier_state=f_state,
                            retrieval_status=prev_p.retrieval_status,
                            extraction_quality_status=q.get("quality_status"),
                            http_status=prev_p.http_status,
                            attempt_count=1,
                            last_attempt_at=prev_p.retrieved_at,
                            source_snapshot_id=prior_snap.snapshot_id,
                            last_snapshot_id=prior_snap.snapshot_id,
                            frozen_context_json=frozen_ctx,
                        )
                        frontier_by_url[p_norm] = fe
                        new_seed_entries.append(fe)
                    else:
                        err_cls, f_st, retry_el, next_retry = classify_retrieval_failure(
                            http_status=prev_p.http_status,
                            error_message=prev_p.error_message,
                            attempt_count=1,
                            max_retry_attempts=self.budget.max_retries_per_url,
                            now_ts=clock(),
                        )
                        fe = CrawlFrontierEntry(
                            candidate_id=candidate_id,
                            authorized_domain=clean_domain,
                            normalized_url=p_norm,
                            original_url=prev_p.requested_url or prev_p.resolved_url,
                            discovery_source="legacy_reconstruct",
                            depth=1,
                            page_type=prev_p.page_type or "OTHER",
                            priority_score=score_page_priority(p_norm, prev_p.page_type or "OTHER", 1),
                            frontier_state=f_st.value,
                            retrieval_status=prev_p.retrieval_status,
                            http_status=prev_p.http_status,
                            attempt_count=1,
                            last_attempt_at=prev_p.retrieved_at,
                            last_error_class=err_cls.value,
                            last_error_message=sanitize_diagnostic_message(prev_p.error_message),
                            retry_eligible=retry_el,
                            next_eligible_retry_at=next_retry,
                            source_snapshot_id=prior_snap.snapshot_id,
                            last_snapshot_id=prior_snap.snapshot_id,
                            frozen_context_json=frozen_ctx,
                        )
                        frontier_by_url[p_norm] = fe
                        new_seed_entries.append(fe)

                if prev_p.retrieval_status == "FETCH_SUCCESS":
                    for lk in (prev_p.links or []):
                        raw_href = lk.get("href", "") if isinstance(lk, dict) else ""
                        if not raw_href:
                            continue
                        abs_url = urllib.parse.urljoin(prev_p.resolved_url or home_url, raw_href)
                        norm_l = normalize_url(abs_url, clean_domain)
                        if norm_l and norm_l not in frontier_by_url and len(frontier_by_url) < self.budget.max_discovered_urls:
                            l_ptype = classify_page_type(norm_l, lk.get("text") if isinstance(lk, dict) else None)
                            fe_l = CrawlFrontierEntry(
                                candidate_id=candidate_id,
                                authorized_domain=clean_domain,
                                normalized_url=norm_l,
                                original_url=abs_url,
                                discovery_source="legacy_reconstruct",
                                parent_url=prev_p.resolved_url,
                                depth=2,
                                page_type=l_ptype,
                                priority_score=_intelligent_score(norm_l, l_ptype, 2, anchor=lk.get("text") if isinstance(lk, dict) else None, parent_u=prev_p.resolved_url),
                                frontier_state=FrontierState.PENDING.value,
                                source_snapshot_id=prior_snap.snapshot_id,
                                frozen_context_json=frozen_ctx,
                            )
                            frontier_by_url[norm_l] = fe_l
                            new_seed_entries.append(fe_l)
                            reconstructed_links += 1

            if reconstructed_links == 0:
                legacy_limitation_note = (
                    "Legacy snapshot had no saved frontier metadata and exposed no additional in-scope links; "
                    "existing snapshot preserved."
                )

        # Seed homepage if not already in frontier
        norm_home = normalize_url(home_url, clean_domain) or home_url
        if norm_home not in frontier_by_url:
            fe_home = CrawlFrontierEntry(
                candidate_id=candidate_id,
                authorized_domain=clean_domain,
                normalized_url=norm_home,
                original_url=home_url,
                discovery_source="seed_home",
                depth=0,
                page_type="home",
                priority_score=score_page_priority(norm_home, "home", 0),
                frontier_state=FrontierState.PENDING.value,
                source_snapshot_id=resume_snapshot_id,
                frozen_context_json=frozen_ctx,
            )
            frontier_by_url[norm_home] = fe_home
            new_seed_entries.append(fe_home)

        # Seed sitemap URLs not yet in frontier
        for sm_url in sitemap_urls:
            if len(frontier_by_url) >= self.budget.max_discovered_urls:
                break
            norm_sm = normalize_url(sm_url, clean_domain)
            if norm_sm and norm_sm not in frontier_by_url:
                ptype = classify_page_type(norm_sm)
                fe_sm = CrawlFrontierEntry(
                    candidate_id=candidate_id,
                    authorized_domain=clean_domain,
                    normalized_url=norm_sm,
                    original_url=sm_url,
                    discovery_source="sitemap",
                    depth=1,
                    page_type=ptype,
                    priority_score=_intelligent_score(norm_sm, ptype, 1),
                    frontier_state=FrontierState.PENDING.value,
                    source_snapshot_id=resume_snapshot_id,
                    frozen_context_json=frozen_ctx,
                )
                frontier_by_url[norm_sm] = fe_sm
                new_seed_entries.append(fe_sm)

        if has_durable_frontier and new_seed_entries:
            self.snapshot_store.upsert_frontier_entries(new_seed_entries, allow_state_overwrite=False)

        run_id: Optional[str] = None
        if has_durable_frontier:
            run_id = self.snapshot_store.start_crawl_run(
                candidate_id=candidate_id,
                authorized_domain=clean_domain,
                parent_snapshot_id=resume_snapshot_id,
                requested_max_pages=self.budget.max_pages,
                previous_pages_count=previous_pages_count,
            )

        # Check crawl-delay from robots.txt if available
        effective_delay = self.budget.crawl_delay_seconds
        if rp:
            try:
                r_delay = rp.crawl_delay("SalesAI-Research")
                if r_delay and r_delay > effective_delay:
                    effective_delay = min(r_delay, 2.0)
            except Exception:
                pass

        # Helper to collect currently eligible URLs from frontier_by_url
        def _is_entry_eligible(entry: CrawlFrontierEntry, now_ts: float) -> bool:
            if entry.frontier_state == FrontierState.PENDING.value:
                return True
            if (
                entry.frontier_state == FrontierState.TRANSIENT_FAILURE.value
                and entry.retry_eligible
                and is_retry_window_elapsed(entry.next_eligible_retry_at, now_ts=now_ts)
            ):
                return True
            return False

        def _count_frontier_states() -> Dict[str, int]:
            pending_c = 0
            retry_el_c = 0
            terminal_c = 0
            incomplete_c = 0
            for fe in frontier_by_url.values():
                if fe.frontier_state == FrontierState.PENDING.value:
                    pending_c += 1
                elif fe.frontier_state == FrontierState.TRANSIENT_FAILURE.value:
                    if fe.retry_eligible:
                        retry_el_c += 1
                    else:
                        terminal_c += 1
                elif fe.frontier_state == FrontierState.TERMINAL_FAILURE.value:
                    terminal_c += 1
                elif fe.frontier_state == FrontierState.INCOMPLETE_EXTRACTION.value:
                    incomplete_c += 1
            return {
                "pending": pending_c,
                "retry_eligible": retry_el_c,
                "remaining": pending_c + retry_el_c,
                "terminal": terminal_c,
                "incomplete": incomplete_c,
            }

        def _count_usable_pages() -> int:
            return sum(
                1
                for pe in page_evidences
                if pe.retrieval_status == "FETCH_SUCCESS" and assess_page_evidence_quality(pe).get("is_ai_eligible")
            )

        # Pre-loop check: if resuming and no eligible URLs exist right now, return cleanly without redundant snapshot
        initial_eligible = [fe for fe in frontier_by_url.values() if _is_entry_eligible(fe, clock())]
        if resume_snapshot_id and not initial_eligible:
            counts = _count_frontier_states()
            usable_c = _count_usable_pages()
            completed_iso = datetime.now(timezone.utc).isoformat()
            if counts["remaining"] == 0:
                cont_status = "frontier_exhausted"
                crawl_status = "complete"
                diag = (
                    f"Frontier exhausted: 0 pending URLs remaining. "
                    f"Preserved active snapshot {resume_snapshot_id} ({previous_pages_count} retrieved, {usable_c} usable)."
                )
            else:
                cont_status = "no_eligible_pending"
                crawl_status = "partial"
                diag = (
                    f"No URLs currently eligible for retry ({counts['retry_eligible']} transient failure(s) awaiting backoff window). "
                    f"Preserved active snapshot {resume_snapshot_id}."
                )
            if legacy_limitation_note:
                diag += f" Note: {legacy_limitation_note}"
            if run_id and has_durable_frontier:
                self.snapshot_store.finish_crawl_run(
                    run_id,
                    status=cont_status.upper(),
                    result_snapshot_id=resume_snapshot_id,
                    previous_pages_count=previous_pages_count,
                    newly_retrieved_count=0,
                    usable_content_count=usable_c,
                    remaining_frontier_count=counts["remaining"],
                    retry_eligible_failures_count=counts["retry_eligible"],
                    terminal_failures_count=counts["terminal"],
                    incomplete_extraction_count=counts["incomplete"],
                    diagnostic_summary=diag,
                )
            return CrawlSummary(
                snapshot_id=resume_snapshot_id,
                status=crawl_status,
                continuation_status=cont_status,
                parent_snapshot_id=resume_snapshot_id,
                pages_discovered=len(frontier_by_url),
                pages_attempted=0,
                pages_succeeded=previous_pages_count,
                pages_failed=0,
                total_bytes_downloaded=0,
                duration_seconds=max(0.0, clock() - start_time),
                started_at=start_iso,
                completed_at=completed_iso,
                content_checksum=prior_snap.content_checksum if prior_snap else "",
                diagnostic_info=diag,
                page_evidences=page_evidences,
                previous_pages_count=previous_pages_count,
                newly_fetched_count=0,
                remaining_urls_count=counts["remaining"],
                robots_status=robots_diag,
                usable_content_count=usable_c,
                retry_eligible_failures_count=counts["retry_eligible"],
                terminal_failures_count=counts["terminal"],
                incomplete_extraction_count=counts["incomplete"],
                legacy_limitation_note=legacy_limitation_note,
            )

        # 4. Bounded Crawl Loop: max_pages, max_http_attempts, timeout, and total bytes
        max_http_attempts = (
            self.budget.max_http_attempts
            if self.budget.max_http_attempts > 0
            else max(self.budget.max_pages * 3, self.budget.max_pages + 10)
        )
        pages_attempted = 0
        newly_succeeded = 0
        pages_failed = 0
        total_bytes = 0
        attempted_this_run: Set[str] = set()
        observed_migration_proposal: Optional[Dict[str, Any]] = None
        rejected_urls_reasons: Dict[str, str] = {}
        recovery_attempted_count = 0
        recovery_succeeded_count = 0
        rendering_avail = get_local_browser_rendering_availability(self.rendering_policy).to_dict()
        recovery_service = BoundedContentRecoveryService(
            policy=self.rendering_policy,
            browser_adapter=self.browser_adapter,
            clock_fn=clock,
        )

        while newly_succeeded < self.budget.max_pages and pages_attempted < max_http_attempts:
            now_ts = clock()
            if (now_ts - start_time) > self.budget.total_timeout_seconds:
                logger.info(f"Crawl total timeout reached ({self.budget.total_timeout_seconds}s) for {clean_domain}")
                break
            if total_bytes >= self.budget.max_total_bytes:
                logger.info(f"Crawl total byte limit reached ({self.budget.max_total_bytes} bytes) for {clean_domain}")
                break

            eligible_candidates = [
                fe
                for fe in frontier_by_url.values()
                if fe.normalized_url not in attempted_this_run and _is_entry_eligible(fe, now_ts)
            ]
            if not eligible_candidates:
                break

            eligible_candidates.sort(key=lambda e: (-e.priority_score, e.depth, e.normalized_url))
            entry = eligible_candidates[0]
            cur_url = entry.normalized_url
            cur_ptype = entry.page_type
            depth = entry.depth
            attempted_this_run.add(cur_url)

            # Check robots.txt rules
            if rp and not rp.can_fetch("SalesAI-Research", cur_url):
                entry.frontier_state = FrontierState.SECURITY_BLOCKED.value
                entry.retrieval_status = "ROBOTS_DISALLOWED"
                entry.last_error_class = RetrievalErrorClass.ROBOTS_DISALLOWED.value
                entry.last_error_message = "Disallowed by robots.txt"
                entry.retry_eligible = False
                entry.next_eligible_retry_at = None
                entry.attempt_count += 1
                entry.last_attempt_at = datetime.now(timezone.utc).isoformat()
                entry.updated_at = entry.last_attempt_at
                if has_durable_frontier:
                    self.snapshot_store.upsert_frontier_entries([entry], allow_state_overwrite=True)

                # Capture valid public cross-domain redirect as a PROPOSED migration (zero auto-fetch!)
                obs_redir = getattr(fetch_res, "observed_cross_domain_redirect", None)
                if obs_redir and obs_redir.get("target_url"):
                    if self.domain_migration_store is not None:
                        recorded = self.domain_migration_store.record_observed_cross_domain_redirect(
                            candidate_id=candidate_id,
                            source_domain=clean_domain,
                            target_url=obs_redir["target_url"],
                            http_status=obs_redir.get("http_status"),
                        )
                        if recorded:
                            observed_migration_proposal = recorded
                    elif observed_migration_proposal is None:
                        observed_migration_proposal = {
                            "candidate_id": candidate_id,
                            "source_domain": clean_domain,
                            "target_domain": obs_redir.get("target_domain"),
                            "observed_redirect_url": obs_redir.get("target_url"),
                            "http_status": obs_redir.get("http_status"),
                            "status": "PROPOSED",
                        }
                continue

            if effective_delay > 0:
                time.sleep(effective_delay)

            # Fetch page (strictly outside any DB transaction)
            pages_attempted += 1
            self._current_authorized_domain = clean_domain
            fetch_res = self._fetch_page(cur_url, cur_ptype, authorized_domain=clean_domain)
            attempt_iso = datetime.now(timezone.utc).isoformat()
            entry.attempt_count += 1
            entry.last_attempt_at = attempt_iso
            entry.updated_at = attempt_iso

            if fetch_res.status == "FETCH_SUCCESS":
                newly_succeeded += 1
                raw_bytes_len = len(fetch_res.raw_html.encode("utf-8")) if fetch_res.raw_html else 0
                total_bytes += raw_bytes_len

                ev_id = f"EV_{next_ev_seq:02d}"
                next_ev_seq += 1
                eq_status = getattr(fetch_res, "extraction_quality_status", None)
                eq_json = dict(getattr(fetch_res, "extraction_quality_json", None) or {})
                body_sha = getattr(fetch_res, "body_content_sha256", None)
                raw_sha = getattr(fetch_res, "raw_response_sha256", None)
                final_cleaned_text = fetch_res.text_content or ""

                # PHASE-02B-04: Bounded content recovery for eligible incomplete static extractions
                if eq_status in RECOVERABLE_QUALITY_STATES:
                    recovery_attempted_count += 1
                    rec_res = recovery_service.recover_page(
                        url=cur_url,
                        authorized_domain=clean_domain,
                        raw_html=fetch_res.raw_html,
                        http_status=fetch_res.http_status,
                        original_retrieval_status=fetch_res.status,
                        original_extraction_quality=eq_status,
                    )
                    # Count any browser rendering network requests toward explicit attempt budget
                    if rec_res.network_request_count > 0:
                        pages_attempted += rec_res.network_request_count
                    eq_json["recovery_metadata"] = rec_res.to_metadata_dict()
                    if rec_res.recovery_succeeded:
                        recovery_succeeded_count += 1
                        final_cleaned_text = rec_res.recovered_text
                        eq_status = rec_res.recovery_quality
                        body_sha = rec_res.content_fingerprint
                        eq_json["quality_status"] = eq_status
                        eq_json["is_ai_eligible"] = True
                        eq_json["needs_recovery"] = False
                        eq_json["extracted_body_chars"] = len(final_cleaned_text)
                        eq_json["body_content_sha256"] = body_sha

                if body_sha:
                    c_hash = body_sha
                elif eq_status and eq_status != ExtractionQualityStatus.CONTENT_VALID.value:
                    c_hash = hashlib.sha256(
                        f"non_eligible:{eq_status}:{cur_url}:{raw_sha or ''}".encode("utf-8")
                    ).hexdigest()
                else:
                    c_hash = hashlib.sha256(final_cleaned_text.encode("utf-8")).hexdigest()

                pe = PageEvidence(
                    snapshot_id="",
                    evidence_id=ev_id,
                    requested_url=cur_url,
                    resolved_url=fetch_res.url,
                    page_type=fetch_res.page_type,
                    http_status=fetch_res.http_status,
                    retrieval_status=fetch_res.status,
                    retrieved_at=attempt_iso,
                    title=fetch_res.title,
                    meta_description=fetch_res.meta_description,
                    content_sha256=c_hash,
                    cleaned_text=final_cleaned_text,
                    raw_html=fetch_res.raw_html,
                    links=fetch_res.links,
                    forms=fetch_res.forms,
                    structured_data=fetch_res.structured_data,
                    error_message=fetch_res.error_message,
                    extraction_quality_status=eq_status,
                    extraction_quality_json=eq_json or None,
                    body_content_sha256=body_sha,
                    raw_response_sha256=raw_sha,
                )
                page_evidences.append(pe)

                # Separate HTTP retrieval success from extraction quality (02B-01 retention)
                is_incomplete_ext = bool(eq_status and eq_status in NON_ELIGIBLE_QUALITY_STATES)
                entry.frontier_state = (
                    FrontierState.INCOMPLETE_EXTRACTION.value
                    if is_incomplete_ext
                    else FrontierState.RETRIEVED.value
                )
                entry.retrieval_status = fetch_res.status
                entry.extraction_quality_status = eq_status
                entry.http_status = fetch_res.http_status
                entry.page_type = fetch_res.page_type
                entry.last_error_class = None
                entry.last_error_message = None
                entry.retry_eligible = False
                entry.next_eligible_retry_at = None

                # Discover new links within depth & inventory bounds
                newly_discovered: List[CrawlFrontierEntry] = []
                if depth < self.budget.max_depth and len(frontier_by_url) < self.budget.max_discovered_urls:
                    for lk in fetch_res.links:
                        if len(frontier_by_url) >= self.budget.max_discovered_urls:
                            break
                        raw_href = lk.get("href", "")
                        abs_url = urllib.parse.urljoin(cur_url, raw_href)
                        norm_l, rej_reason = validate_and_normalize_crawl_url(
                            abs_url, clean_domain, raw_href=raw_href
                        )
                        if rej_reason:
                            if rej_reason not in ("out_of_scope_domain", "disallowed_file_extension", "empty_url"):
                                rejected_urls_reasons[str(raw_href or abs_url)[:200]] = rej_reason
                            continue
                        if norm_l and norm_l not in frontier_by_url:
                            l_ptype = classify_page_type(norm_l, lk.get("text"))
                            fe_new = CrawlFrontierEntry(
                                candidate_id=candidate_id,
                                authorized_domain=clean_domain,
                                normalized_url=norm_l,
                                original_url=abs_url,
                                discovery_source="page_link",
                                parent_url=cur_url,
                                depth=depth + 1,
                                page_type=l_ptype,
                                priority_score=_intelligent_score(norm_l, l_ptype, depth + 1, anchor=lk.get("text"), parent_u=cur_url),
                                frontier_state=FrontierState.PENDING.value,
                                source_snapshot_id=resume_snapshot_id,
                                frozen_context_json=frozen_ctx,
                            )
                            frontier_by_url[norm_l] = fe_new
                            newly_discovered.append(fe_new)

                if has_durable_frontier:
                    self.snapshot_store.upsert_frontier_entries([entry], allow_state_overwrite=True)
                    if newly_discovered:
                        self.snapshot_store.upsert_frontier_entries(newly_discovered, allow_state_overwrite=False)

                # Capture valid public cross-domain redirect as a PROPOSED migration (zero auto-fetch!)
                obs_redir = getattr(fetch_res, "observed_cross_domain_redirect", None)
                if obs_redir and obs_redir.get("target_url"):
                    if self.domain_migration_store is not None:
                        recorded = self.domain_migration_store.record_observed_cross_domain_redirect(
                            candidate_id=candidate_id,
                            source_domain=clean_domain,
                            target_url=obs_redir["target_url"],
                            http_status=obs_redir.get("http_status"),
                        )
                        if recorded:
                            observed_migration_proposal = recorded
                    elif observed_migration_proposal is None:
                        observed_migration_proposal = {
                            "candidate_id": candidate_id,
                            "source_domain": clean_domain,
                            "target_domain": obs_redir.get("target_domain"),
                            "observed_redirect_url": obs_redir.get("target_url"),
                            "http_status": obs_redir.get("http_status"),
                            "status": "PROPOSED",
                        }
            else:
                pages_failed += 1
                err_cls, f_st, retry_el, next_retry = classify_retrieval_failure(
                    exc=getattr(fetch_res, "fetch_exception", None),
                    http_status=getattr(fetch_res, "http_status", None),
                    headers=getattr(fetch_res, "response_headers", None),
                    error_message=fetch_res.error_message,
                    attempt_count=entry.attempt_count,
                    max_retry_attempts=self.budget.max_retries_per_url,
                    now_ts=clock(),
                )
                entry.frontier_state = f_st.value
                entry.retrieval_status = fetch_res.status
                entry.http_status = getattr(fetch_res, "http_status", 0)
                entry.last_error_class = err_cls.value
                entry.last_error_message = sanitize_diagnostic_message(fetch_res.error_message)
                entry.retry_eligible = retry_el
                entry.next_eligible_retry_at = next_retry

                if has_durable_frontier:
                    self.snapshot_store.upsert_frontier_entries([entry], allow_state_overwrite=True)

                # Capture valid public cross-domain redirect as a PROPOSED migration (zero auto-fetch!)
                obs_redir = getattr(fetch_res, "observed_cross_domain_redirect", None)
                if obs_redir and obs_redir.get("target_url"):
                    if self.domain_migration_store is not None:
                        recorded = self.domain_migration_store.record_observed_cross_domain_redirect(
                            candidate_id=candidate_id,
                            source_domain=clean_domain,
                            target_url=obs_redir["target_url"],
                            http_status=obs_redir.get("http_status"),
                        )
                        if recorded:
                            observed_migration_proposal = recorded
                    elif observed_migration_proposal is None:
                        observed_migration_proposal = {
                            "candidate_id": candidate_id,
                            "source_domain": clean_domain,
                            "target_domain": obs_redir.get("target_domain"),
                            "observed_redirect_url": obs_redir.get("target_url"),
                            "http_status": obs_redir.get("http_status"),
                            "status": "PROPOSED",
                        }

                if fetch_res.status in ("BLOCKED_UNSAFE", "FETCH_FAILED"):
                    ev_id = f"EV_{next_ev_seq:02d}"
                    next_ev_seq += 1
                    pe = PageEvidence(
                        snapshot_id="",
                        evidence_id=ev_id,
                        requested_url=cur_url,
                        resolved_url=cur_url,
                        page_type=cur_ptype,
                        http_status=getattr(fetch_res, "http_status", 0),
                        retrieval_status=fetch_res.status,
                        retrieved_at=attempt_iso,
                        title=None,
                        meta_description=None,
                        content_sha256="0" * 64,
                        cleaned_text="",
                        raw_html=None,
                        links=[],
                        forms=[],
                        structured_data=[],
                        error_message=fetch_res.error_message,
                    )
                    page_evidences.append(pe)

        duration = max(0.0, clock() - start_time)
        completed_iso = datetime.now(timezone.utc).isoformat()
        total_succeeded = previous_pages_count + newly_succeeded
        counts = _count_frontier_states()
        usable_c = _count_usable_pages()

        # Determine crawl & continuation status
        if total_succeeded == 0:
            crawl_status = "failed"
            cont_status = "failed"
        elif counts["remaining"] == 0:
            crawl_status = "complete"
            cont_status = "frontier_exhausted" if resume_snapshot_id else "completed"
        else:
            crawl_status = "partial"
            cont_status = "partial" if newly_succeeded > 0 else "no_eligible_pending"

        diag = (
            f"Crawl {crawl_status} ({cont_status}): Previous pages={previous_pages_count}, "
            f"Newly fetched={newly_succeeded}, Usable={usable_c}, Total succeeded={total_succeeded}, "
            f"Remaining frontier={counts['remaining']} (pending={counts['pending']}, retryable={counts['retry_eligible']}), "
            f"Terminal failures={counts['terminal']}, Incomplete extraction={counts['incomplete']}, "
            f"Discovered inventory={len(frontier_by_url)}, Robots: {robots_diag}."
        )
        if legacy_limitation_note:
            diag += f" Note: {legacy_limitation_note}"

        # Snapshot safety:
        # - On resume with 0 newly retrieved pages, preserve existing active snapshot (do NOT replace it!)
        # - On newly retrieved pages > 0 (or fresh crawl with pages > 0), create immutable child snapshot
        snapshot_id = ""
        combined_checksum = ""
        if resume_snapshot_id and newly_succeeded == 0:
            snapshot_id = resume_snapshot_id
            combined_checksum = prior_snap.content_checksum if prior_snap else ""
        elif total_succeeded > 0 and self.snapshot_store:
            snapshot = self.snapshot_store.create_snapshot(
                candidate_id=candidate_id,
                canonical_domain=clean_domain,
                company_name=company_name,
                pages=page_evidences,
                research_status=crawl_status,
                diagnostic_info=diag,
                parent_snapshot_id=resume_snapshot_id,
            )
            snapshot_id = snapshot.snapshot_id
            combined_checksum = snapshot.content_checksum
            # STAB-05B-R: Preserve operator's saved MANUAL_OVERRIDE selection across cumulative continuation
            if resume_snapshot_id and prior_snap is not None and hasattr(self.snapshot_store, "remap_page_selection_for_continuation"):
                try:
                    self.snapshot_store.remap_page_selection_for_continuation(
                        candidate_id=candidate_id,
                        old_snapshot=prior_snap,
                        new_snapshot=snapshot,
                    )
                except Exception as remap_exc:
                    logger.warning(f"Failed to remap manual selection across continuation {resume_snapshot_id} -> {snapshot_id}: {remap_exc}")

        if run_id and has_durable_frontier:
            self.snapshot_store.finish_crawl_run(
                run_id,
                status=cont_status.upper(),
                result_snapshot_id=snapshot_id or resume_snapshot_id,
                previous_pages_count=previous_pages_count,
                newly_retrieved_count=newly_succeeded,
                usable_content_count=usable_c,
                remaining_frontier_count=counts["remaining"],
                retry_eligible_failures_count=counts["retry_eligible"],
                terminal_failures_count=counts["terminal"],
                incomplete_extraction_count=counts["incomplete"],
                diagnostic_summary=diag,
            )

        return CrawlSummary(
            snapshot_id=snapshot_id,
            status=crawl_status,
            continuation_status=cont_status,
            parent_snapshot_id=resume_snapshot_id,
            pages_discovered=len(frontier_by_url),
            pages_attempted=pages_attempted,
            pages_succeeded=total_succeeded,
            pages_failed=pages_failed,
            total_bytes_downloaded=total_bytes,
            duration_seconds=duration,
            started_at=start_iso,
            completed_at=completed_iso,
            content_checksum=combined_checksum,
            diagnostic_info=diag,
            page_evidences=page_evidences,
            previous_pages_count=previous_pages_count,
            newly_fetched_count=newly_succeeded,
            remaining_urls_count=counts["remaining"],
            robots_status=robots_diag,
            usable_content_count=usable_c,
            retry_eligible_failures_count=counts["retry_eligible"],
            terminal_failures_count=counts["terminal"],
            incomplete_extraction_count=counts["incomplete"],
            legacy_limitation_note=legacy_limitation_note,
            observed_migration_proposal=observed_migration_proposal,
            recovery_attempted_count=recovery_attempted_count,
            recovery_succeeded_count=recovery_succeeded_count,
            rendering_availability=rendering_avail,
            knowledge_provenance=self._last_knowledge_provenance,
            rejected_urls_count=len(rejected_urls_reasons),
            rejected_urls_reasons=dict(rejected_urls_reasons),
        )

    def _fetch_robots_txt(self, domain: str) -> Tuple[Optional[urllib.robotparser.RobotFileParser], str]:
        """Fetches and parses robots.txt with safe limits, returning (parser, status_diagnostic)."""
        robots_url = f"https://{domain}/robots.txt"
        try:
            validate_public_url(robots_url)
            opener = urllib.request.build_opener(SafeDomainRedirectHandler(authorized_domain=domain, max_redirects=3))
            req = urllib.request.Request(
                robots_url,
                headers={"User-Agent": "SalesAI-Research/2.0"}
            )
            with opener.open(req, timeout=5.0) as resp:
                if resp.status == 200:
                    lines = resp.read(65536).decode("utf-8", errors="replace").splitlines()
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(lines)
                    return rp, "Parsed successfully (HTTP 200)"
                elif resp.status in (401, 403):
                    return None, f"Access restricted (HTTP {resp.status}) - Default allow public"
                else:
                    return None, f"Not found / unavailable (HTTP {resp.status}) - Default allow public"
        except Exception as e:
            return None, f"Fetch error ({type(e).__name__}: {e}) - Policy: Default allow public"

    def _discover_sitemap_urls(self, domain: str) -> List[str]:
        """Discovers candidate URLs from standard sitemap.xml locations."""
        discovered: List[str] = []
        candidate_sitemaps = [
            f"https://{domain}/sitemap.xml",
            f"https://{domain}/sitemap_index.xml",
            f"https://{domain}/wp-sitemap.xml",
        ]

        for s_url in candidate_sitemaps:
            try:
                validate_public_url(s_url)
                opener = urllib.request.build_opener(SafeDomainRedirectHandler(authorized_domain=domain, max_redirects=3))
                req = urllib.request.Request(
                    s_url,
                    headers={"User-Agent": "SalesAI-Research/2.0"}
                )
                with opener.open(req, timeout=5.0) as resp:
                    if resp.status == 200:
                        raw_xml = resp.read(500_000)
                        urls = self._parse_sitemap_xml(raw_xml, domain)
                        discovered.extend(urls)
                        if discovered:
                            break
            except Exception:
                continue

        return list(dict.fromkeys(discovered))

    def _parse_sitemap_xml(self, xml_bytes: bytes, domain: str) -> List[str]:
        """Parses sitemap XML (both regular urlset and sitemapindex) safely."""
        urls: List[str] = []
        try:
            root = ET.fromstring(xml_bytes)
            tag = root.tag.lower()
            if "urlset" in tag:
                for elem in root.findall(".//{*}loc"):
                    if elem.text:
                        norm = normalize_url(elem.text.strip(), domain)
                        if norm:
                            urls.append(norm)
            elif "sitemapindex" in tag:
                sub_sitemaps = [elem.text.strip() for elem in root.findall(".//{*}loc") if elem.text]
                for sub_sm in sub_sitemaps[:3]:
                    try:
                        validate_public_url(sub_sm)
                        opener = urllib.request.build_opener(SafeDomainRedirectHandler(authorized_domain=domain, max_redirects=3))
                        req = urllib.request.Request(sub_sm, headers={"User-Agent": "SalesAI-Research/2.0"})
                        with opener.open(req, timeout=5.0) as resp:
                            if resp.status == 200:
                                sub_xml = resp.read(500_000)
                                urls.extend(self._parse_sitemap_xml(sub_xml, domain))
                    except Exception:
                        pass
        except Exception:
            pass
        return urls

    def _fetch_page(self, url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        """Fetches an individual page with SSRF checks, in-scope redirect bounds, size caps, and DOM parsing."""
        res = PageFetchResult(url=url, page_type=page_type, status="FETCH_SUCCESS")

        # 1. SSRF check
        try:
            validate_public_url(url)
        except SSRFValidationError as e:
            res.status = "BLOCKED_UNSAFE"
            res.error_message = str(e)
            return res
        except Exception as e:
            res.status = "FETCH_FAILED"
            res.error_message = str(e)
            return res

        # 2. HTTP GET with SafeDomainRedirectHandler
        redirect_handler = None
        try:
            auth_dom = authorized_domain or getattr(self, '_current_authorized_domain', None) or urllib.parse.urlsplit(url).hostname or ''
            redirect_handler = SafeDomainRedirectHandler(authorized_domain=auth_dom, max_redirects=3)
            opener = urllib.request.build_opener(redirect_handler)
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SalesAI-Local-Research/2.0",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9",
                }
            )
            with opener.open(req, timeout=self.budget.per_page_timeout_seconds) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if "text/html" not in content_type and "text/plain" not in content_type and "application/xhtml" not in content_type:
                    res.status = "FETCH_FAILED"
                    res.error_message = f"Unsupported content-type: {content_type}"
                    return res

                raw_bytes = resp.read(self.budget.max_page_bytes)
                html_text = raw_bytes.decode("utf-8", errors="replace")
                res.raw_html = html_text
                res.http_status = getattr(resp, "status", 200)

                report = extract_html_content_with_quality(
                    html_text,
                    url=res.url,
                    http_status=res.http_status,
                )
                res.structured_data.extend(report.structured_data)
                res.forms.extend(report.forms)
                res.links.extend(report.links)
                res.title = report.title
                res.meta_description = report.meta_description
                res.text_content = report.extracted_body_text
                res.extraction_quality_status = report.quality_status.value
                res.extraction_quality_json = report.to_metadata_dict()
                res.body_content_sha256 = report.body_content_sha256
                res.raw_response_sha256 = report.raw_response_sha256

                # Re-classify with full DOM context (title, headings, body text)
                refined_class = classify_page(
                    url=res.url,
                    title=res.title,
                    cleaned_text=res.text_content,
                    headings=report.headings,
                )
                res.page_type = refined_class.category.value

        except SSRFValidationError as e:
            res.status = "BLOCKED_UNSAFE"
            res.error_message = str(e)
            res.fetch_exception = e
            if redirect_handler is not None and redirect_handler.observed_cross_domain_redirect:
                res.observed_cross_domain_redirect = redirect_handler.observed_cross_domain_redirect
        except urllib.error.HTTPError as e:
            res.status = "FETCH_FAILED"
            res.http_status = int(getattr(e, "code", 0) or 0)
            res.error_message = f"HTTP {res.http_status}: {getattr(e, 'reason', '')}".strip()
            res.response_headers = dict(e.headers.items()) if getattr(e, "headers", None) else {}
            res.fetch_exception = e
        except Exception as e:
            res.status = "FETCH_FAILED"
            res.error_message = str(e)
            res.fetch_exception = e

        return res
