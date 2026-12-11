"""
sales_engine/research/content_extraction.py
PHASE-02B-01: Deterministic HTML Content Extraction & Quality Assessment.

Separates HTTP retrieval status (e.g. FETCH_SUCCESS / HTTP 200) from actual
content extraction quality, prevents false exact-duplicate hashing on title-only
or empty bodies, preserves unique footer contact/identity facts, and never
executes retrieved JavaScript.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

EXTRACTION_VERSION = "2.1.0"
EXTRACTION_METHOD = "bs4_semantic_v2_1"


class ExtractionQualityStatus(str, Enum):
    CONTENT_VALID = "CONTENT_VALID"
    TITLE_ONLY = "TITLE_ONLY"
    EMPTY_BODY = "EMPTY_BODY"
    BOILERPLATE_ONLY = "BOILERPLATE_ONLY"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    RENDERING_SUSPECTED = "RENDERING_SUSPECTED"
    LEGACY_UNVERIFIED = "LEGACY_UNVERIFIED"


NON_ELIGIBLE_QUALITY_STATES = frozenset(
    {
        ExtractionQualityStatus.TITLE_ONLY.value,
        ExtractionQualityStatus.EMPTY_BODY.value,
        ExtractionQualityStatus.BOILERPLATE_ONLY.value,
        ExtractionQualityStatus.EXTRACTION_FAILED.value,
        ExtractionQualityStatus.RENDERING_SUSPECTED.value,
    }
)

_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+|00)\d{1,3}[\s.\-]?\(?\d{1,4}\)?[\s.\-]?\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{2,4})?|\b0\d{1,3}[\s.\-]\d{5,8}\b")
_LEGAL_ID_RE = re.compile(
    r"\b(?:p\.?\s*iva|partita\s+iva|c\.?\s*f\.?|codice\s+fiscale|vat|ust[\-\s]?idnr|siret|siren|kvk|btw|rea)\s*[:#]?\s*[A-Z0-9.\-\s]{6,20}\b",
    re.IGNORECASE,
)
_SOFT_ERROR_RE = re.compile(
    r"\b(?:404\s+not\s+found|page\s+not\s+found|pagina\s+non\s+trovata|seite\s+nicht\s+gefunden|page\s+introuvable|access\s+denied|forbidden|error\s+404|under\s+construction|coming\s+soon)\b",
    re.IGNORECASE,
)
_BOILERPLATE_NOISE_RE = re.compile(
    r"\b(?:cookie|cookies|privacy\s+policy|accept\s+all|accetta\s+tutti|all\s+rights\s+reserved|tutti\s+i\s+diritti\s+riservati|alle\s+rechte\s+vorbehalten|tous\s+droits\s+reserves|powered\s+by|skip\s+to\s+content)\b",
    re.IGNORECASE,
)
_JS_SHELL_MSG_RE = re.compile(
    r"(?:enable\s+javascript|you\s+need\s+to\s+enable\s+javascript|javascript\s+(?:is\s+required|must\s+be\s+enabled)|loading\.\.\.)",
    re.IGNORECASE,
)
_COOKIE_CLASS_ID_RE = re.compile(
    r"(?:cookie|consent|gdpr|banner|popup|modal|newsletter|overlay)",
    re.IGNORECASE,
)
_JS_ROOT_IDS = frozenset({"root", "app", "__next", "__nuxt", "gatsby-focus-wrapper"})


@dataclass
class ExtractionQualityReport:
    quality_status: ExtractionQualityStatus
    extracted_body_text: str
    extracted_body_chars: int
    title: Optional[str] = None
    title_chars: int = 0
    meta_description: Optional[str] = None
    metadata_chars: int = 0
    body_content_sha256: Optional[str] = None
    raw_response_sha256: Optional[str] = None
    title_metadata_sha256: Optional[str] = None
    has_meaningful_content: bool = False
    has_unique_contact_or_identity_facts: bool = False
    boilerplate_ratio: Optional[float] = None
    extraction_method: str = EXTRACTION_METHOD
    extraction_version: str = EXTRACTION_VERSION
    limitations: List[str] = field(default_factory=list)
    decision_reasons: List[str] = field(default_factory=list)
    is_ai_eligible: bool = False
    needs_recovery: bool = False
    structured_data: List[Dict[str, Any]] = field(default_factory=list)
    headings: List[str] = field(default_factory=list)
    links: List[Dict[str, str]] = field(default_factory=list)
    forms: List[Dict[str, Any]] = field(default_factory=list)

    def to_metadata_dict(self) -> Dict[str, Any]:
        return {
            "quality_status": self.quality_status.value,
            "extracted_body_chars": self.extracted_body_chars,
            "title_chars": self.title_chars,
            "metadata_chars": self.metadata_chars,
            "body_content_sha256": self.body_content_sha256,
            "raw_response_sha256": self.raw_response_sha256,
            "title_metadata_sha256": self.title_metadata_sha256,
            "has_meaningful_content": self.has_meaningful_content,
            "has_unique_contact_or_identity_facts": self.has_unique_contact_or_identity_facts,
            "boilerplate_ratio": self.boilerplate_ratio,
            "extraction_method": self.extraction_method,
            "extraction_version": self.extraction_version,
            "limitations": list(self.limitations),
            "decision_reasons": list(self.decision_reasons),
            "is_ai_eligible": self.is_ai_eligible,
            "needs_recovery": self.needs_recovery,
        }


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _extract_contact_identity_facts(text: str, structured_data: List[Dict[str, Any]]) -> List[str]:
    facts: List[str] = []
    for m in _EMAIL_RE.findall(text or ""):
        if m not in facts:
            facts.append(m)
    for m in _PHONE_RE.findall(text or ""):
        cleaned = _norm_ws(m)
        if len(cleaned) >= 7 and cleaned not in facts:
            facts.append(cleaned)
    for m in _LEGAL_ID_RE.findall(text or ""):
        cleaned = _norm_ws(m)
        if cleaned not in facts:
            facts.append(cleaned)
    for sd in structured_data:
        if not isinstance(sd, dict):
            continue
        t = str(sd.get("@type") or "").lower()
        if any(k in t for k in ("organization", "localbusiness", "corporation", "professionalservice", "contactpoint")):
            for fld in ("name", "email", "telephone", "vatID", "taxID"):
                val = sd.get(fld)
                if isinstance(val, str) and val.strip() and val.strip() not in facts:
                    facts.append(f"{fld}: {val.strip()}")
            addr = sd.get("address")
            if isinstance(addr, dict):
                parts = [str(addr.get(k)).strip() for k in ("streetAddress", "postalCode", "addressLocality", "addressCountry") if addr.get(k)]
                if parts:
                    facts.append("Address: " + ", ".join(parts))
    return facts


def extract_html_content_with_quality(
    html_text: str,
    *,
    url: str = "",
    http_status: int = 200,
) -> ExtractionQualityReport:
    """
    Safely parse HTML using BeautifulSoup without executing any scripts.
    Separates <head><title>/meta from <body> content, removes repetitive nav/cookie
    chrome while preserving unique footer contact/legal identity facts, and classifies
    extraction quality explicitly.
    """
    raw_html = html_text or ""
    raw_sha = _sha256_text(raw_html) if raw_html else None

    if not raw_html.strip():
        return ExtractionQualityReport(
            quality_status=ExtractionQualityStatus.EMPTY_BODY,
            extracted_body_text="",
            extracted_body_chars=0,
            raw_response_sha256=raw_sha,
            limitations=["Empty HTML response body"],
            decision_reasons=["No HTML bytes to extract"],
            is_ai_eligible=False,
            needs_recovery=True,
        )

    try:
        soup = BeautifulSoup(raw_html, "html.parser")
    except Exception as exc:
        return ExtractionQualityReport(
            quality_status=ExtractionQualityStatus.EXTRACTION_FAILED,
            extracted_body_text="",
            extracted_body_chars=0,
            raw_response_sha256=raw_sha,
            limitations=[f"HTML parse exception: {exc}"],
            decision_reasons=["BeautifulSoup failed to parse HTML"],
            is_ai_eligible=False,
            needs_recovery=True,
        )

    # 1. Structured JSON-LD extraction BEFORE decomposing scripts
    structured_data: List[Dict[str, Any]] = []
    script_tags = soup.find_all("script")
    script_count = len(script_tags)
    for s in script_tags:
        if (s.get("type") or "").strip().lower() == "application/ld+json" and s.string:
            try:
                parsed_json = json.loads(s.string)
                if isinstance(parsed_json, list):
                    structured_data.extend([x for x in parsed_json if isinstance(x, dict)])
                elif isinstance(parsed_json, dict):
                    structured_data.append(parsed_json)
            except Exception:
                pass

    # 2. Forms & anchor links BEFORE stripping nav/footer
    forms: List[Dict[str, Any]] = []
    for f in soup.find_all("form"):
        forms.append(
            {
                "action": f.get("action", ""),
                "method": f.get("method", "GET").upper(),
                "fields": [
                    inp.get("name")
                    for inp in f.find_all(["input", "textarea", "select"])
                    if inp.get("name")
                ],
            }
        )

    links: List[Dict[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if href and not href.lower().startswith("javascript:"):
            links.append({"text": _norm_ws(a.get_text()), "href": href})

    # 3. Title & metadata (kept separate from body!)
    title = _norm_ws(soup.title.string) if (soup.title and soup.title.string) else None
    meta_desc = None
    meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta_tag and meta_tag.get("content"):
        meta_desc = _norm_ws(meta_tag["content"])
    if not meta_desc:
        og_desc = soup.find("meta", attrs={"property": re.compile(r"^og:description$", re.I)})
        if og_desc and og_desc.get("content"):
            meta_desc = _norm_ws(og_desc["content"])

    title_chars = len(title or "")
    metadata_chars = len(meta_desc or "")
    title_meta_sha = _sha256_text(f"{title or ''}|{meta_desc or ''}") if (title or meta_desc) else None

    # Detect JS-shell hints BEFORE decomposing scripts/noscript
    noscript_text = _norm_ws(" ".join(ns.get_text(" ", strip=True) for ns in soup.find_all("noscript")))
    has_js_root_shell = False
    for div in soup.find_all(["div", "main"], id=True):
        if str(div.get("id") or "").strip().lower() in _JS_ROOT_IDS and not _norm_ws(div.get_text(" ", strip=True)):
            has_js_root_shell = True
            break

    # 4. Work strictly on <body> (never include <head><title> in body text!)
    body_tag = soup.body
    if body_tag is None:
        # Fragment HTML without <body>: remove <head> if present
        if soup.head:
            soup.head.decompose()
        body_tag = soup

    # Preserve unique contact/legal facts from footer/header BEFORE stripping boilerplate
    footer_header_text = _norm_ws(
        " ".join(t.get_text(" ", strip=True) for t in body_tag.find_all(["footer", "header"]))
    )
    preserved_footer_facts = _extract_contact_identity_facts(footer_header_text, structured_data)

    # Measure raw body length before chrome stripping (for boilerplate ratio)
    for tag in body_tag(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    raw_visible_body = _norm_ws(body_tag.get_text(" ", strip=True))
    raw_visible_len = len(raw_visible_body)

    # Strip repetitive navigation, cookie/consent banners, header, footer
    for tag in body_tag.find_all(["nav", "header", "footer", "aside"]):
        tag.decompose()
    for tag in list(body_tag.find_all(True)):
        if getattr(tag, "attrs", None) is None:
            continue
        cls_id = " ".join(
            [str(tag.get("id") or "")]
            + ([str(c) for c in tag.get("class")] if isinstance(tag.get("class"), list) else [str(tag.get("class") or "")])
        )
        if cls_id and _COOKIE_CLASS_ID_RE.search(cls_id):
            # Only strip cookie/consent blocks if they are small overlays (<1200 chars)
            if len(_norm_ws(tag.get_text(" ", strip=True))) < 1200:
                tag.decompose()

    headings = [_norm_ws(h.get_text(" ", strip=True)) for h in body_tag.find_all(["h1", "h2", "h3"]) if _norm_ws(h.get_text(" ", strip=True))]

    # Prefer semantic <main> / <article> if substantive
    main_el = body_tag.find("main") or body_tag.find("article")
    main_text = _norm_ws(main_el.get_text(" ", strip=True)) if main_el else ""
    full_clean_body = _norm_ws(body_tag.get_text(" ", strip=True))
    extracted_body = main_text if len(main_text) >= 80 else full_clean_body

    # Re-attach preserved unique contact/legal identity facts if not already in extracted_body
    missing_facts = [f for f in preserved_footer_facts if f.lower() not in extracted_body.lower()]
    if missing_facts:
        fact_line = " | ".join(missing_facts)
        extracted_body = f"{extracted_body}\n{fact_line}".strip() if extracted_body else fact_line

    all_facts = _extract_contact_identity_facts(extracted_body, structured_data)
    has_unique_facts = len(all_facts) > 0
    body_chars = len(extracted_body)
    boilerplate_ratio = (
        round(max(0.0, (raw_visible_len - min(raw_visible_len, body_chars)) / raw_visible_len), 3)
        if raw_visible_len > 0
        else None
    )

    # 5. Classify ExtractionQualityStatus deterministically
    reasons: List[str] = []
    limitations: List[str] = []

    norm_body_cmp = _norm_ws(extracted_body).lower()
    norm_title_cmp = _norm_ws(title or "").lower()

    # Check JS-dependent shell first when body is empty or only a JS-enable notice
    if (body_chars == 0 or _JS_SHELL_MSG_RE.search(extracted_body)) and (
        has_js_root_shell or _JS_SHELL_MSG_RE.search(noscript_text) or (script_count >= 2 and body_chars < 30)
    ):
        status = ExtractionQualityStatus.RENDERING_SUSPECTED
        reasons.append("Empty or JS-placeholder body with SPA root/script indicators (suspected JS rendering)")
        limitations.append("Static HTML extraction yielded no body content; bounded rendering fallback may be required")
    elif body_chars == 0 and not has_unique_facts:
        if title_chars > 0:
            status = ExtractionQualityStatus.TITLE_ONLY
            reasons.append("Only <title>/metadata present; <body> contains no extractable text")
            limitations.append("Title-only extraction is insufficient for company research")
        else:
            status = ExtractionQualityStatus.EMPTY_BODY
            reasons.append("No extractable body text or metadata found")
            limitations.append("Empty body")
    elif norm_title_cmp and norm_body_cmp == norm_title_cmp and not has_unique_facts:
        status = ExtractionQualityStatus.TITLE_ONLY
        reasons.append("Extracted body text duplicates <title> only with no substantive content")
        limitations.append("Title-only extraction")
    elif _SOFT_ERROR_RE.search(extracted_body) and body_chars < 400 and not has_unique_facts:
        status = ExtractionQualityStatus.EXTRACTION_FAILED
        reasons.append("Soft-error page returned under HTTP 200 (e.g. 404/access-denied text)")
        limitations.append("Soft-error HTTP 200 content")
    else:
        # Check boilerplate-only: e.g. only cookie/copyright text and no contact/identity facts and very few non-noise words
        stripped_noise = _BOILERPLATE_NOISE_RE.sub("", extracted_body)
        alpha_words = re.findall(r"[A-Za-zÀ-ÿ]{3,}", stripped_noise)
        if not has_unique_facts and len(alpha_words) < 6:
            status = ExtractionQualityStatus.BOILERPLATE_ONLY
            reasons.append("Remaining text consists of minimal/boilerplate tokens without meaningful evidence")
            limitations.append("Boilerplate-only extraction")
        else:
            status = ExtractionQualityStatus.CONTENT_VALID
            if has_unique_facts:
                reasons.append("Meaningful structured contact/identity facts extracted")
            if len(alpha_words) >= 6:
                reasons.append(f"Meaningful body content extracted ({body_chars} chars, {len(alpha_words)} words)")

    is_valid = status == ExtractionQualityStatus.CONTENT_VALID
    body_sha = _sha256_text(norm_body_cmp) if (is_valid and norm_body_cmp) else None

    return ExtractionQualityReport(
        quality_status=status,
        extracted_body_text=extracted_body,
        extracted_body_chars=body_chars,
        title=title,
        title_chars=title_chars,
        meta_description=meta_desc,
        metadata_chars=metadata_chars,
        body_content_sha256=body_sha,
        raw_response_sha256=raw_sha,
        title_metadata_sha256=title_meta_sha,
        has_meaningful_content=is_valid,
        has_unique_contact_or_identity_facts=has_unique_facts,
        boilerplate_ratio=boilerplate_ratio,
        extraction_method=EXTRACTION_METHOD,
        extraction_version=EXTRACTION_VERSION,
        limitations=limitations,
        decision_reasons=reasons,
        is_ai_eligible=is_valid,
        needs_recovery=not is_valid,
        structured_data=structured_data,
        headings=headings,
        links=links,
        forms=forms,
    )


def assess_page_evidence_quality(page: Any) -> Dict[str, Any]:
    """
    Assess extraction quality for a stored PageEvidence (supports both new v2.1 pages
    with persisted extraction_quality_status and legacy snapshots conservatively at read time).
    """
    persisted_status = getattr(page, "extraction_quality_status", None)
    persisted_meta = getattr(page, "extraction_quality_json", None) or {}
    if persisted_status:
        is_eligible = persisted_status not in NON_ELIGIBLE_QUALITY_STATES
        return {
            "quality_status": persisted_status,
            "is_ai_eligible": bool(persisted_meta.get("is_ai_eligible", is_eligible)),
            "needs_recovery": bool(persisted_meta.get("needs_recovery", not is_eligible)),
            "extracted_body_chars": int(persisted_meta.get("extracted_body_chars", len(page.cleaned_text or ""))),
            "body_content_sha256": getattr(page, "body_content_sha256", None) or persisted_meta.get("body_content_sha256"),
            "decision_reasons": list(persisted_meta.get("decision_reasons") or []),
            "limitations": list(persisted_meta.get("limitations") or []),
        }

    # Conservative read-time assessment for legacy snapshots without persisted quality metadata
    body = _norm_ws(getattr(page, "cleaned_text", "") or "")
    title = _norm_ws(getattr(page, "title", "") or "")
    if not body:
        return {
            "quality_status": ExtractionQualityStatus.EMPTY_BODY.value,
            "is_ai_eligible": False,
            "needs_recovery": True,
            "extracted_body_chars": 0,
            "body_content_sha256": None,
            "decision_reasons": ["Legacy snapshot page has empty cleaned_text"],
            "limitations": ["Empty body"],
        }
    if title and body.lower() == title.lower():
        return {
            "quality_status": ExtractionQualityStatus.TITLE_ONLY.value,
            "is_ai_eligible": False,
            "needs_recovery": True,
            "extracted_body_chars": 0,
            "body_content_sha256": None,
            "decision_reasons": ["Legacy snapshot cleaned_text matches <title> only (title-only extraction)"],
            "limitations": ["Title-only extraction; raw HTML unavailable for re-extraction"],
        }
    return {
        "quality_status": ExtractionQualityStatus.LEGACY_UNVERIFIED.value,
        "is_ai_eligible": True,
        "needs_recovery": False,
        "extracted_body_chars": len(body),
        "body_content_sha256": getattr(page, "content_sha256", None),
        "decision_reasons": ["Legacy snapshot without v2.1 quality metadata; preserved as eligible"],
        "limitations": [],
    }
