"""
sales_engine/research/intelligent_page_selector.py
PHASE-02C-01: Intelligent Multi-Label Page Classification, Safe Local Content
Deduplication, Field-Level Evidence Coverage, and Minimum-Sufficient Selection.

Invariants:
- Reuses 02B-01 extraction quality gates (never sends unusable content to AI).
- Uses VocabularyConsumerAdapter (55 concepts, IT/EN/DE/FR/NL) and approved
  62-service Knowledge Base (single frozen context per selection run).
- Zero paid API calls, zero external embeddings, zero prompt/schema mutations.
- Does NOT assign Company Tier or Priority (prepared for PHASE-02D-02).
- Does NOT authorize financial spend (Commit 69 BudgetLedger & ResearchBudgetStore remain authoritative).
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.research.content_extraction import assess_page_evidence_quality
from sales_engine.research.multilingual_prioritizer import (
    FrozenCrawlIntelligenceContext,
    _GEO_SERVICE_SLUG_RE,
    resolve_frozen_crawl_context,
)
from sales_engine.research.page_classifier import PageCategory, classify_page


SELECTION_POLICY_VERSION = "2.2.0"

RESEARCH_13_FIELDS: Tuple[str, ...] = (
    "company_name",
    "legal_identity",
    "geographic_location",
    "telephone_numbers",
    "business_activities",
    "official_website",
    "responsible_person",
    "descriptions_and_notes",
    "job_advertisement_links",
    "other_links_and_references",
    "contact_email_addresses",
    "priority_level",
    "priority_rationale",
)

FUTURE_QUALIFICATION_CATEGORIES: Tuple[str, ...] = (
    "company_type",
    "engineering_disciplines",
    "scale_and_capacity",
    "project_complexity",
    "bim_maturity",
    "revit_digital_capabilities",
    "commercial_compatibility",
)

# Deterministic local factual anchor extractors
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+|00)\d{1,3}[\s.\-]?\(?\d{1,4}\)?[\s.\-]?\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{2,4})?|\b0\d{1,3}[\s.\-]\d{5,8}\b")
_LEGAL_ID_RE = re.compile(
    r"\b(?:p\.?\s*iva|partita\s+iva|codice\s+fiscale|vat|ust[\-\s]?idnr|hrb|siret|siren|kvk|btw|rea)\s*[:#]?\s*[A-Z0-9.\-\s]{5,20}\b",
    re.IGNORECASE,
)
_LEGAL_FORM_RE = re.compile(
    r"\b(?:s\.?r\.?l\.?|s\.?p\.?a\.?|gmbh|ag|sas|sarl|sa|b\.?v\.?|n\.?v\.?|ltd|plc|inc|llc|ingegneria|ingenieurbüro|bureau\s+d['’]études)\b",
    re.IGNORECASE,
)
_CERT_RE = re.compile(
    r"\b(?:iso[\s\-]?(?:9001|14001|45001|19650|27001)|qualibat|opqibi|soa|leed|breeam|cepas|accredia|tüv|tuv|uni/pdr)\b",
    re.IGNORECASE,
)
_ADDRESS_RE = re.compile(
    r"\b(?:via|viale|piazza|corso|strada|rue|avenue|boulevard|straße|strasse|platz|laan|straat|street|road|ave|zip|cap)\s+[A-Za-zÀ-ÿ0-9\s.,'\-]{3,40}\b",
    re.IGNORECASE,
)
_LEADERSHIP_RE = re.compile(
    r"\b(?:ceo|cto|coo|managing\s+director|founder|partner|amministratore|presidente|direttore\s+tecnico|geschäftsführer|vorstand|gérant|directeur|directie|responsabile)\b",
    re.IGNORECASE,
)
_CAREERS_RE = re.compile(
    r"\b(?:lavora\s+con\s+noi|posizioni\s+aperte|careers?|vacanc(?:y|ies)|hiring|recrutement|offres?\s+d['’]emploi|karriere|stellenangebote|vacatures|werken\s+bij)\b",
    re.IGNORECASE,
)
_PROJECTS_RE = re.compile(
    r"\b(?:progett[oi]|realizzazion[ei]|portfolio|case\s+stud(?:y|ies)|projects?|réalisations?|références?|projekte|referenzen|projecten|ospedale|hospital|bridge|ponte|tunnel|data\s*center|airport)\b",
    re.IGNORECASE,
)
_CLIENTS_RE = re.compile(
    r"\b(?:client[ei]?|committent[ei]|customers?|partners?|clients?|kunden|opdrachtgevers|referenzkunden)\b",
    re.IGNORECASE,
)
_SCALE_RE = re.compile(
    r"\b(?:\d{2,4}\+?\s*(?:employees|dipendenti|ingegneri|engineers|collaboratori|mitarbeiter|collaborateurs|medewerkers|progetti|projects|anni|years|jahre|ans))\b",
    re.IGNORECASE,
)
_PRIVACY_HEAVY_RE = re.compile(
    r"\b(?:gdpr|regolamento\s+ue\s+2016/679|cookie\s+policy|informativa\s+privacy|datenschutzerklärung|politique\s+de\s+confidentialité|trattamento\s+dei\s+dati\s+personali)\b",
    re.IGNORECASE,
)
_GENERIC_NEWS_URL_RE = re.compile(r"(?:/news/|/blog/|/actualites/|/aktuelles/|/nieuws/|/notizie/|/press/)", re.IGNORECASE)
_DISCIPLINE_LABELS: Dict[str, re.Pattern] = {
    "BIM": re.compile(r"\b(?:bim|building\s+information\s+model|ifc|openbim|iso[\s\-]?19650|cde|clash\s+detection|scan[\-\s]to[\-\s]bim)\b", re.IGNORECASE),
    "REVIT": re.compile(r"\b(?:revit|dynamo|navisworks|bim\s*360|autodesk\s+construction\s+cloud|parametric\s+famil)\b", re.IGNORECASE),
    "MEP": re.compile(r"\b(?:mep|hvac|impiant[oi]|termotecn|meccanico|elettrico|tga|haustechnik|cvc|fluides|installatietechniek|plumbing|fire\s+protection)\b", re.IGNORECASE),
    "STRUCTURAL": re.compile(r"\b(?:struttur[ae]|structural|sismic|seismic|tragwerk|statik|génie\s+civil|charpente|constructief|bouwkunde|geotecn)\b", re.IGNORECASE),
    "INFRASTRUCTURE": re.compile(r"\b(?:infrastrutt|infrastructure|bridges?|tunnels?|railways?|ferrov|roads?|strad|ponti|viadott|verkehrsanlagen)\b", re.IGNORECASE),
}


@dataclass
class SelectionOverrideContract:
    """Prepared operator selection override contract for PHASE-02C-02."""
    force_include_urls: List[str] = field(default_factory=list)
    force_exclude_urls: List[str] = field(default_factory=list)
    selection_version: str = SELECTION_POLICY_VERSION
    override_actor: Optional[str] = None


# ---------------------------------------------------------------------------
# 1. Multi-Label Semantic Classification (IT / EN / DE / FR / NL)
# ---------------------------------------------------------------------------

def _extract_factual_anchors(body_text: str, structured_data: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Set[str]]:
    text = body_text or ""
    anchors: Dict[str, Set[str]] = {
        "emails": {m.lower() for m in _EMAIL_RE.findall(text)},
        "phones": {re.sub(r"\s+", "", m) for m in _PHONE_RE.findall(text)},
        "legal_ids": {re.sub(r"\s+", " ", m).strip().upper() for m in _LEGAL_ID_RE.findall(text)},
        "certifications": {re.sub(r"\s+", " ", m).strip().upper() for m in _CERT_RE.findall(text)},
        "disciplines": {lbl for lbl, pat in _DISCIPLINE_LABELS.items() if pat.search(text)},
        "scale_signals": {re.sub(r"\s+", " ", m).strip().lower() for m in _SCALE_RE.findall(text)},
    }
    if structured_data:
        for item in structured_data:
            if isinstance(item, dict):
                if item.get("email"):
                    anchors["emails"].add(str(item["email"]).strip().lower())
                if item.get("telephone"):
                    anchors["phones"].add(re.sub(r"\s+", "", str(item["telephone"])))
                if item.get("vatID") or item.get("taxID"):
                    anchors["legal_ids"].add(str(item.get("vatID") or item.get("taxID")).strip().upper())
    return anchors


def classify_page_multilabel(
    page: Any,
    intelligence_ctx: FrozenCrawlIntelligenceContext,
) -> Dict[str, Any]:
    """
    Assign simultaneous semantic labels to a page using meaningful body content,
    title, URL, structured data, and VocabularyConsumerAdapter (55 concepts,
    IT/EN/DE/FR/NL, 62 services). Never infers capabilities solely from URL/title.
    """
    url = getattr(page, "resolved_url", None) or getattr(page, "requested_url", "") or ""
    title = getattr(page, "title", None) or ""
    body = (getattr(page, "cleaned_text", None) or "").strip()
    structured = getattr(page, "structured_data", None) or []

    # 1. Compatibility primary category via existing PageClassifier
    existing_pt = (getattr(page, "page_type", None) or "").upper()
    valid_cats = {c.value for c in PageCategory}
    if existing_pt in valid_cats:
        primary_cat = existing_pt
    else:
        primary_cat = classify_page(url=url, title=title, cleaned_text=body).category.value

    labels: Set[str] = {primary_cat}
    path_low = (urllib.parse.urlsplit(url).path or "/").lower()

    # 2. VocabularyConsumerAdapter analysis strictly grounded in body content
    # (pass body_text so capabilities are NOT inferred from URL/title alone!)
    vocab_body = intelligence_ctx.vocab_adapter.analyze_for_page_selection(
        url="",
        title="",
        body_text=body,
    )
    matched_concepts = sorted({m.concept_id for m in (vocab_body.matches or [])})
    pybim_services = sorted({
        ms.service_id
        for ms in (getattr(vocab_body, "mapped_services", None) or [])
        if getattr(ms, "service_id", None)
    })
    detected_languages = sorted(
        set(
            getattr(vocab_body, "detected_languages", None)
            or [getattr(m, "language", "") for m in (vocab_body.matches or []) if getattr(m, "language", None)]
        )
    )

    # 3. Body-grounded discipline & semantic labels
    anchors = _extract_factual_anchors(body, structured)
    for disc in anchors["disciplines"]:
        labels.add(disc)
    if anchors["certifications"]:
        labels.add("CERTIFICATIONS")
    if anchors["legal_ids"] or _LEGAL_FORM_RE.search(body):
        labels.add("COMPANY_IDENTITY")
    if anchors["emails"] or anchors["phones"] or _ADDRESS_RE.search(body):
        labels.add("CONTACT")
    if _LEADERSHIP_RE.search(body):
        labels.add("TEAM")
    if _CAREERS_RE.search(body):
        labels.add("CAREERS")
    if _PROJECTS_RE.search(body):
        labels.add("PROJECTS")
    if _CLIENTS_RE.search(body):
        labels.add("CLIENTS_REFERENCES")

    # Distinguish privacy-heavy legal boilerplate vs useful identity/clients
    privacy_hits = len(_PRIVACY_HEAVY_RE.findall(body))
    is_privacy_boilerplate = (
        ("/privacy" in path_low or "/cookie" in path_low or privacy_hits >= 2)
        and len(anchors["disciplines"]) == 0
        and not _PROJECTS_RE.search(body)
        and not _CLIENTS_RE.search(body)
    )
    if is_privacy_boilerplate:
        labels.add("LEGAL_BOILERPLATE")

    # Distinguish generic news vs technical news
    is_generic_news = bool(
        _GENERIC_NEWS_URL_RE.search(path_low)
        and len(anchors["disciplines"]) == 0
        and len(matched_concepts) == 0
        and not _PROJECTS_RE.search(body)
    )
    if is_generic_news:
        labels.add("NEWS_GENERAL")
    elif _GENERIC_NEWS_URL_RE.search(path_low):
        labels.add("NEWS_TECHNICAL")

    # French / German / Dutch / Italian company & service body signals (no BIM required!)
    if re.search(r"\b(?:agence|société|entreprise|qui\s+sommes[\-\s]nous|chi\s+siamo|über\s+uns|over\s+ons|about\s+us)\b", body, re.IGNORECASE):
        labels.add("ABOUT_COMPANY")
    if re.search(r"\b(?:servizi|services|prestations|leistungen|diensten|ingegneria|ingénierie|engineering|progettazione)\b", body, re.IGNORECASE):
        labels.add("SERVICES")

    return {
        "primary_category": primary_cat,
        "labels": sorted(labels),
        "matched_concepts": matched_concepts,
        "pybim_service_ids": pybim_services,
        "detected_languages": detected_languages,
        "anchors": anchors,
        "is_privacy_boilerplate": is_privacy_boilerplate,
        "is_generic_news": is_generic_news,
    }


# ---------------------------------------------------------------------------
# 2. Safe Local Exact & Near-Duplicate Detection (Zero Paid Embeddings)
# ---------------------------------------------------------------------------

def _body_shingles(text: str, k: int = 4) -> Set[str]:
    tokens = re.findall(r"[a-zà-ÿ0-9]{3,}", (text or "").lower())
    if len(tokens) < k:
        return set(tokens)
    return {" ".join(tokens[i : i + k]) for i in range(len(tokens) - k + 1)}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _anchor_union(anchors: Dict[str, Set[str]]) -> Set[str]:
    out: Set[str] = set()
    for vals in anchors.values():
        out.update(vals)
    return out


def deduplicate_eligible_pages(
    eligible_items: List[Dict[str, Any]],
    *,
    near_dup_threshold: float = 0.78,
    geo_template_threshold: float = 0.58,
) -> Tuple[List[Dict[str, Any]], Dict[str, str], List[Dict[str, Any]]]:
    """
    Deterministic exact + near-duplicate detection over meaningful body content.
    - Never collapses uncertain cross-language pages without shared evidence.
    - Never discards a near-duplicate that introduces unique factual anchors
      (emails, phones, legal IDs, certifications, engineering disciplines, scale).
    - Preserves full duplicate-group provenance & representative URL.
    """
    omitted_dups: Dict[str, str] = {}
    duplicate_groups: List[Dict[str, Any]] = []

    # Sort deterministically so representative selection is reproducible:
    # highest unique anchor richness -> longest body -> original snapshot order
    ordered = [
        it
        for _, it in sorted(
            enumerate(eligible_items),
            key=lambda pair: (
                -len(_anchor_union(pair[1]["classification"]["anchors"])),
                -len(pair[1]["body"]),
                pair[0],
            ),
        )
    ]

    representatives: List[Dict[str, Any]] = []
    rep_shingles: List[Set[str]] = []
    rep_anchors: List[Set[str]] = []
    groups_by_rep_idx: Dict[int, Dict[str, Any]] = {}

    for item in ordered:
        url = item["url"]
        c_hash = item["content_hash"]
        shingles = _body_shingles(item["body"])
        item_anchors = _anchor_union(item["classification"]["anchors"])
        item_langs = set(item["classification"]["detected_languages"])
        is_geo_slug = bool(_GEO_SERVICE_SLUG_RE.search(urllib.parse.urlsplit(url).path or ""))

        matched_rep_idx: Optional[int] = None
        match_sim = 0.0
        match_kind = ""

        for idx, rep in enumerate(representatives):
            # 1. Exact duplicate on valid body_content_sha256
            if c_hash == rep["content_hash"]:
                matched_rep_idx = idx
                match_sim = 1.0
                match_kind = "exact"
                break

            # 2. Multilingual guard: if both pages have disjoint detected languages,
            # do NOT treat as near-duplicate (retain distinct evidence when uncertain)
            rep_langs = set(rep["classification"]["detected_languages"])
            if item_langs and rep_langs and item_langs.isdisjoint(rep_langs):
                continue

            sim = _jaccard(shingles, rep_shingles[idx])
            rep_is_geo = bool(_GEO_SERVICE_SLUG_RE.search(urllib.parse.urlsplit(rep["url"]).path or ""))
            threshold = geo_template_threshold if (is_geo_slug and rep_is_geo) else near_dup_threshold

            if sim >= threshold and len(shingles) >= 8:
                matched_rep_idx = idx
                match_sim = round(sim, 3)
                match_kind = "geo_template_near_duplicate" if (is_geo_slug and rep_is_geo) else "near_duplicate"
                break

        if matched_rep_idx is None:
            rep_idx = len(representatives)
            representatives.append(item)
            rep_shingles.append(shingles)
            rep_anchors.append(set(item_anchors))
            groups_by_rep_idx[rep_idx] = {
                "group_id": f"dup_{rep_idx + 1:02d}",
                "representative_url": url,
                "duplicate_urls": [],
                "retained_for_unique_facts": [],
                "match_kind": None,
                "max_similarity": 0.0,
            }
            continue

        # Exact duplicate: omit cleanly
        grp = groups_by_rep_idx[matched_rep_idx]
        rep_url = representatives[matched_rep_idx]["url"]
        if match_kind == "exact":
            omitted_dups[url] = "Exact duplicate page content"
            grp["duplicate_urls"].append({"url": url, "similarity": 1.0, "kind": "exact"})
            grp["match_kind"] = grp["match_kind"] or "exact"
            grp["max_similarity"] = max(grp["max_similarity"], 1.0)
            continue

        # Near-duplicate: check if item carries ANY unique factual anchors absent from representative
        unique_facts = sorted(item_anchors - rep_anchors[matched_rep_idx])
        if unique_facts:
            # Retain page to preserve unique facts!
            item["unique_evidence_retained"] = unique_facts
            representatives.append(item)
            rep_shingles.append(shingles)
            rep_anchors.append(set(item_anchors))
            groups_by_rep_idx[len(representatives) - 1] = {
                "group_id": f"dup_{len(representatives):02d}",
                "representative_url": url,
                "duplicate_urls": [],
                "retained_for_unique_facts": [],
                "match_kind": None,
                "max_similarity": 0.0,
            }
            grp["retained_for_unique_facts"].append({
                "url": url,
                "similarity": match_sim,
                "unique_facts": unique_facts[:8],
            })
        else:
            omitted_dups[url] = (
                f"Near-duplicate content ({match_kind}, similarity={match_sim:.2f}) "
                f"of representative {rep_url}"
            )
            grp["duplicate_urls"].append({"url": url, "similarity": match_sim, "kind": match_kind})
            grp["match_kind"] = grp["match_kind"] or match_kind
            grp["max_similarity"] = max(grp["max_similarity"], match_sim)

    for grp in groups_by_rep_idx.values():
        if grp["duplicate_urls"] or grp["retained_for_unique_facts"]:
            duplicate_groups.append(grp)

    return representatives, omitted_dups, duplicate_groups


# ---------------------------------------------------------------------------
# 3. Field-Level Evidence Coverage Matrix (13 Fields + 7 Future Qual Categories)
# ---------------------------------------------------------------------------

def map_page_to_field_coverage(item: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    """Map a classified eligible page to supported 13-field slots & future 02D-02 categories."""
    cls = item["classification"]
    labels = set(cls["labels"])
    anchors = cls["anchors"]
    body = item["body"]
    fields: Set[str] = {"official_website", "company_name"}
    qual_cats: Set[str] = set()

    if anchors["legal_ids"] or "COMPANY_IDENTITY" in labels:
        fields.add("legal_identity")
        qual_cats.add("company_type")
    if _ADDRESS_RE.search(body) or "CONTACT" in labels:
        fields.add("geographic_location")
    if anchors["phones"]:
        fields.add("telephone_numbers")
    if anchors["emails"]:
        fields.add("contact_email_addresses")
    if "SERVICES" in labels or anchors["disciplines"] or cls["matched_concepts"]:
        fields.add("business_activities")
        fields.add("priority_level")
        fields.add("priority_rationale")
        qual_cats.add("engineering_disciplines")
        qual_cats.add("commercial_compatibility")
    if "TEAM" in labels or _LEADERSHIP_RE.search(body):
        fields.add("responsible_person")
        qual_cats.add("scale_and_capacity")
    if "ABOUT_COMPANY" in labels or "PROJECTS" in labels or "CERTIFICATIONS" in labels:
        fields.add("descriptions_and_notes")
        qual_cats.add("company_type")
    if "CAREERS" in labels:
        fields.add("job_advertisement_links")
        qual_cats.add("scale_and_capacity")
    if "PROJECTS" in labels or "CLIENTS_REFERENCES" in labels or "CERTIFICATIONS" in labels:
        fields.add("other_links_and_references")
        qual_cats.add("project_complexity")
    if anchors["scale_signals"]:
        qual_cats.add("scale_and_capacity")
    if "BIM" in labels:
        qual_cats.add("bim_maturity")
    if "REVIT" in labels:
        qual_cats.add("revit_digital_capabilities")

    return fields, qual_cats


# ---------------------------------------------------------------------------
# 4. Intelligent Minimum-Sufficient Selection & Plan Provenance
# ---------------------------------------------------------------------------

def run_intelligent_page_selection(
    snapshot: Any,
    *,
    max_total_chars: int = 160_000,
    max_total_pages: int = 25,
    knowledge_session: Optional[Any] = None,
    knowledge_context: Optional[Any] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    overrides: Optional[SelectionOverrideContract] = None,
    stop_on_marginal_redundancy: bool = True,
) -> Tuple[List[Any], Dict[str, str], Dict[str, Any]]:
    """
    Deterministic, evidence-aware, minimum-sufficient AI page selector.
    Returns (selected_pages, omitted_pages_reasons, selection_metadata) matching
    the existing select_pages_for_analysis() contract while enriching metadata.
    """
    intel_ctx = resolve_frozen_crawl_context(
        knowledge_session=knowledge_session,
        knowledge_context=knowledge_context,
    )
    approved_set = {
        k for k, v in (approved_fields or {}).items()
        if v is not None and str(v).strip() not in ("", "Not Found", "None", "Unassigned")
    }
    force_inc = set(overrides.force_include_urls) if overrides else set()
    force_exc = set(overrides.force_exclude_urls) if overrides else set()

    omitted_pages_reasons: Dict[str, str] = {}
    pages_retrieved = 0
    title_only_or_failed_pages = 0
    needs_recovery_pages = 0
    quality_counts: Dict[str, int] = {}

    eligible_items: List[Dict[str, Any]] = []
    for p in snapshot.pages:
        target_url = p.resolved_url or p.requested_url
        if p.retrieval_status != "FETCH_SUCCESS":
            omitted_pages_reasons[target_url] = f"Retrieval status was {p.retrieval_status}"
            continue

        pages_retrieved += 1
        q = assess_page_evidence_quality(p)
        q_status = q["quality_status"]
        quality_counts[q_status] = quality_counts.get(q_status, 0) + 1
        if q.get("needs_recovery"):
            needs_recovery_pages += 1

        if not q.get("is_ai_eligible"):
            title_only_or_failed_pages += 1
            reason_detail = (q.get("decision_reasons") or ["Insufficient usable body content"])[0]
            omitted_pages_reasons[target_url] = f"Extraction quality {q_status}: {reason_detail}"
            continue

        body = (p.cleaned_text or "").strip()
        if not body:
            title_only_or_failed_pages += 1
            omitted_pages_reasons[target_url] = "Extraction quality EMPTY_BODY: Page cleaned text content is empty"
            continue

        if target_url in force_exc:
            omitted_pages_reasons[target_url] = "Operator override: manually excluded"
            continue

        c_hash = (
            q.get("body_content_sha256")
            or getattr(p, "body_content_sha256", None)
            or p.content_sha256
            or hashlib.sha256(body.encode("utf-8")).hexdigest()
        )
        cls = classify_page_multilabel(p, intel_ctx)
        # Keep page.page_type populated for downstream compatibility
        p.page_type = cls["primary_category"]

        item = {
            "page": p,
            "url": target_url,
            "body": body,
            "content_hash": c_hash,
            "quality": q,
            "classification": cls,
            "unique_evidence_retained": [],
        }
        f_cov, q_cov = map_page_to_field_coverage(item)
        item["field_coverage"] = f_cov
        item["qual_coverage"] = q_cov
        eligible_items.append(item)

    # Step 2: Exact + Near-Duplicate Detection (with unique-fact preservation)
    deduped_items, dup_omitted, duplicate_groups = deduplicate_eligible_pages(eligible_items)
    omitted_pages_reasons.update(dup_omitted)
    valid_duplicate_pages = len(dup_omitted)

    # Record discovered category counts across non-duplicate usable pages
    discovered_category_counts: Dict[str, int] = {cat.value: 0 for cat in PageCategory}
    for it in deduped_items:
        pc = it["classification"]["primary_category"]
        discovered_category_counts[pc] = discovered_category_counts.get(pc, 0) + 1

    # Step 3: Greedy Marginal-Value Minimum-Sufficient Selection
    selected_items: List[Dict[str, Any]] = []
    remaining_pool = list(deduped_items)
    covered_fields: Set[str] = set()
    covered_qual_cats: Set[str] = set()
    seen_anchors: Set[str] = set()
    current_chars = 0

    # Check legal ID contradiction across all deduped pages (for coverage visibility)
    all_legal_ids: Set[str] = set()
    for it in deduped_items:
        all_legal_ids.update(it["classification"]["anchors"]["legal_ids"])
    legal_id_contradiction = len(all_legal_ids) > 1

    while remaining_pool and len(selected_items) < max_total_pages:
        best_idx: Optional[int] = None
        best_score = -10_000.0
        best_reasons: List[str] = []

        for idx, it in enumerate(remaining_pool):
            cls = it["classification"]
            url = it["url"]
            new_fields = it["field_coverage"] - covered_fields
            new_qual = it["qual_coverage"] - covered_qual_cats
            new_anchors = _anchor_union(cls["anchors"]) - seen_anchors

            # Base marginal value
            score = 0.0
            reasons: List[str] = []

            if url in force_inc:
                score += 1000.0
                reasons.append("operator_force_include")

            if new_fields:
                # Prioritize uncovered fields (slightly higher weight if not yet operator-approved,
                # while still preserving identity/context fields!)
                unapproved_new = new_fields - approved_set
                score += len(unapproved_new) * 28.0 + len(new_fields - unapproved_new) * 14.0
                reasons.append(f"new_fields:{','.join(sorted(new_fields)[:4])}")

            if new_qual:
                score += len(new_qual) * 18.0
                reasons.append(f"qual_coverage:{','.join(sorted(new_qual)[:3])}")

            if new_anchors:
                score += min(40.0, len(new_anchors) * 12.0)
                reasons.append(f"unique_facts:{len(new_anchors)}")

            if it["unique_evidence_retained"]:
                score += 20.0
                reasons.append("retained_unique_near_dup_facts")

            # Engineering & pyBIM service relevance (NO BIM keyword required!)
            if cls["matched_concepts"]:
                score += min(25.0, len(cls["matched_concepts"]) * 5.0)
                reasons.append(f"concepts:{len(cls['matched_concepts'])}")
            if cls["pybim_service_ids"]:
                score += min(15.0, len(cls["pybim_service_ids"]) * 3.0)

            # High-value core categories boost
            lbls = set(cls["labels"])
            if "SERVICES" in lbls or "ABOUT_COMPANY" in lbls or "CONTACT" in lbls:
                score += 10.0
            if "PROJECTS" in lbls or "CERTIFICATIONS" in lbls or "CAREERS" in lbls or "CLIENTS_REFERENCES" in lbls:
                score += 12.0

            # Demote excessive privacy boilerplate & generic news
            if cls["is_privacy_boilerplate"]:
                score -= 45.0
                reasons.append("privacy_boilerplate_demoted")
            if cls["is_generic_news"]:
                score -= 35.0
                reasons.append("generic_news_demoted")

            # Deterministic tie-breaking: higher score, then lexical URL
            if score > best_score or (score == best_score and best_idx is not None and url < remaining_pool[best_idx]["url"]):
                best_score = score
                best_idx = idx
                best_reasons = reasons

        if best_idx is None:
            break

        chosen = remaining_pool.pop(best_idx)
        p_len = len(chosen["body"])

        # Minimum-sufficient stopping rule: do NOT blindly fill max_total_pages with
        # zero-marginal-value / boilerplate / generic-news pages once core evidence is covered
        chosen_new_fields = chosen["field_coverage"] - covered_fields
        chosen_new_qual = chosen["qual_coverage"] - covered_qual_cats
        chosen_new_anchors = _anchor_union(chosen["classification"]["anchors"]) - seen_anchors
        has_marginal_value = bool(
            chosen_new_fields
            or chosen_new_qual
            or chosen_new_anchors
            or chosen["url"] in force_inc
            or (
                not chosen["classification"]["is_privacy_boilerplate"]
                and not chosen["classification"]["is_generic_news"]
                and best_score >= 25.0
            )
        )
        if stop_on_marginal_redundancy and selected_items and not has_marginal_value:
            omitted_pages_reasons[chosen["url"]] = (
                "Redundant low-marginal-value page (minimum sufficient evidence already covered)"
            )
            continue

        if current_chars + p_len > max_total_chars and selected_items:
            omitted_pages_reasons[chosen["url"]] = f"Exceeded AI context character ceiling ({max_total_chars} chars)"
            continue

        chosen["selection_score"] = round(best_score, 2)
        chosen["contribution_reasons"] = best_reasons or ["core_evidence"]
        selected_items.append(chosen)
        current_chars += p_len
        covered_fields.update(chosen["field_coverage"])
        covered_qual_cats.update(chosen["qual_coverage"])
        seen_anchors.update(_anchor_union(chosen["classification"]["anchors"]))

    # Any leftovers beyond max_total_pages
    for leftover in remaining_pool:
        omitted_pages_reasons[leftover["url"]] = f"Exceeded max AI page selection limit ({max_total_pages} pages)"

    selected_pages = [it["page"] for it in selected_items]
    selected_category_counts: Dict[str, int] = {}
    for it in selected_items:
        pc = it["classification"]["primary_category"]
        selected_category_counts[pc] = selected_category_counts.get(pc, 0) + 1

    missing_mandatory = [
        cat for cat in ("SERVICES", "ABOUT_COMPANY", "CONTACT")
        if discovered_category_counts.get(cat, 0) == 0
    ]

    # Build 13-field coverage summary (clearly separating POTENTIAL vs VERIFIED/APPROVED)
    field_coverage_matrix: Dict[str, Dict[str, Any]] = {}
    for f_name in RESEARCH_13_FIELDS:
        supporting_urls = [it["url"] for it in selected_items if f_name in it["field_coverage"]]
        if f_name == "legal_identity" and legal_id_contradiction:
            f_status = "CONTRADICTORY_POTENTIAL"
        elif f_name in approved_set:
            f_status = "OPERATOR_APPROVED"
        elif supporting_urls:
            f_status = "POTENTIAL_EVIDENCE"
        else:
            f_status = "MISSING"
        field_coverage_matrix[f_name] = {
            "status": f_status,
            "supporting_urls": supporting_urls,
            "is_verified": f_name in approved_set,
        }

    missing_evidence_fields = [
        f for f, info in field_coverage_matrix.items() if info["status"] == "MISSING"
    ]

    # Deterministic selection plan fingerprint (for stale/incompatible plan detection)
    plan_payload = {
        "policy_version": SELECTION_POLICY_VERSION,
        "snapshot_id": getattr(snapshot, "snapshot_id", ""),
        "snapshot_checksum": getattr(snapshot, "content_checksum", ""),
        "knowledge_provenance": intel_ctx.provenance,
        "selected": [(it["url"], it["content_hash"]) for it in selected_items],
    }
    plan_fingerprint = hashlib.sha256(
        str(sorted(plan_payload.items())).encode("utf-8")
    ).hexdigest()

    selection_metadata: Dict[str, Any] = {
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "selection_plan_fingerprint": plan_fingerprint,
        "snapshot_id": getattr(snapshot, "snapshot_id", ""),
        "snapshot_checksum": getattr(snapshot, "content_checksum", ""),
        "knowledge_provenance": intel_ctx.provenance,
        "total_snapshot_pages": len(snapshot.pages),
        "valid_pages_count": len(deduped_items),
        "selected_pages_count": len(selected_pages),
        "omitted_pages_count": len(omitted_pages_reasons),
        "selected_chars": current_chars,
        "discovered_category_counts": discovered_category_counts,
        "selected_category_counts": selected_category_counts,
        "missing_mandatory_categories": missing_mandatory,
        "extraction_quality_summary": {
            "pages_retrieved": pages_retrieved,
            "usable_content_pages": len(deduped_items),
            "selected_usable_pages": len(selected_pages),
            "title_only_or_failed_pages": title_only_or_failed_pages,
            "valid_duplicate_pages": valid_duplicate_pages,
            "needs_recovery_pages": needs_recovery_pages,
            "actual_body_chars": current_chars,
            "quality_counts": quality_counts,
            "has_usable_content": len(selected_pages) > 0,
        },
        "field_coverage_matrix": field_coverage_matrix,
        "covered_fields_count": sum(1 for v in field_coverage_matrix.values() if v["status"] != "MISSING"),
        "missing_evidence_fields": missing_evidence_fields,
        "future_qualification_coverage": sorted(covered_qual_cats),
        "duplicate_groups": duplicate_groups,
        "selected_pages_preview": [
            {
                "url": it["url"],
                "title": it["page"].title or "Untitled",
                "category": it["classification"]["primary_category"],
                "labels": it["classification"]["labels"],
                "languages": it["classification"]["detected_languages"],
                "field_coverage": sorted(it["field_coverage"]),
                "contribution_reasons": it["contribution_reasons"],
                "unique_evidence_retained": it["unique_evidence_retained"],
                "content_fingerprint": it["content_hash"][:16],
                "chars": len(it["body"]),
            }
            for it in selected_items
        ],
        "omitted_pages_preview": [
            {"url": url, "reason": reason}
            for url, reason in omitted_pages_reasons.items()
        ],
    }

    return selected_pages, omitted_pages_reasons, selection_metadata


def validate_selection_plan_freshness(
    selection_metadata: Dict[str, Any],
    snapshot: Any,
    *,
    expected_knowledge_snapshot_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Detect stale or incompatible selection plans before execution."""
    if not selection_metadata:
        return False, "Missing selection plan metadata."
    if selection_metadata.get("snapshot_id") != getattr(snapshot, "snapshot_id", ""):
        return False, "Selection plan snapshot_id does not match target snapshot."
    if selection_metadata.get("snapshot_checksum") != getattr(snapshot, "content_checksum", ""):
        return False, "Selection plan snapshot_checksum is stale (snapshot content changed)."
    if selection_metadata.get("selection_policy_version") != SELECTION_POLICY_VERSION:
        return False, "Selection plan policy version is outdated."
    if expected_knowledge_snapshot_id:
        plan_kb = (selection_metadata.get("knowledge_provenance") or {}).get("snapshot_id")
        if plan_kb and plan_kb != expected_knowledge_snapshot_id:
            return False, "Selection plan knowledge snapshot is stale."
    return True, None
