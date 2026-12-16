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


SELECTION_POLICY_VERSION = "2.3.0"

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


_PROJECT_ENTITY_RE = re.compile(
    r"\b(?:Ospedale|Hospital|Krankenhaus|Hôpital|Ziekenhuis|Ponte|Bridge|Brücke|Pont|Tunnel|Stazione|Station|Aeroporto|Airport|Data\s*Center|Torre|Tower|Campus|Stadio|Stadium|Linea|Metro|Autostrada|Porto|Port)\s+[A-ZÀ-Ý][A-Za-zÀ-ÿ0-9'\-]{2,}(?:\s+[A-ZÀ-Ý][A-Za-zÀ-ÿ0-9'\-]{2,})?\b"
)
_EXPLICIT_CLIENT_PROJECT_RE = re.compile(
    r"\b(?:cliente|committente|client|auftraggeber|progetto|project|projekt|projet)\s*[:\-]\s*([A-ZÀ-Ý][A-Za-zÀ-ÿ0-9&.,'\-\s]{3,40})",
    re.IGNORECASE,
)


@dataclass
class SelectionOverrideContract:
    """Operator selection override & persistence contract (PHASE-02C-02)."""
    force_include_urls: List[str] = field(default_factory=list)
    force_exclude_urls: List[str] = field(default_factory=list)
    selected_evidence_ids: Optional[List[str]] = None
    selection_mode: str = "AUTOMATIC"  # "AUTOMATIC" | "MANUAL_OVERRIDE" | "RECOMMENDED_RESTORED"
    selection_version: str = SELECTION_POLICY_VERSION
    override_actor: Optional[str] = None


# ---------------------------------------------------------------------------
# 1. Multi-Label Semantic Classification (IT / EN / DE / FR / NL)
# ---------------------------------------------------------------------------

def _extract_factual_anchors(
    body_text: str,
    structured_data: Optional[List[Dict[str, Any]]] = None,
    title: Optional[str] = None,
) -> Dict[str, Set[str]]:
    text = body_text or ""
    project_entities: Set[str] = set()
    for m in _PROJECT_ENTITY_RE.findall(text):
        project_entities.add(re.sub(r"\s+", " ", m).strip().lower())
    for m in _EXPLICIT_CLIENT_PROJECT_RE.findall(text):
        cleaned = re.sub(r"\s+", " ", m).strip(" .,;:-").lower()
        if len(cleaned) >= 4:
            project_entities.add(cleaned)

    anchors: Dict[str, Set[str]] = {
        "emails": {m.lower() for m in _EMAIL_RE.findall(text)},
        "phones": {re.sub(r"\s+", "", m) for m in _PHONE_RE.findall(text)},
        "legal_ids": {re.sub(r"\s+", " ", m).strip().upper() for m in _LEGAL_ID_RE.findall(text)},
        "certifications": {re.sub(r"\s+", " ", m).strip().upper() for m in _CERT_RE.findall(text)},
        "disciplines": {lbl for lbl, pat in _DISCIPLINE_LABELS.items() if pat.search(text)},
        "scale_signals": {re.sub(r"\s+", " ", m).strip().lower() for m in _SCALE_RE.findall(text)},
        "projects_and_clients": project_entities,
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


_VOCAB_SIGNAL_SENTENCE_RE = re.compile(
    r"[^.!?\n]{0,120}\b(?:bim|revit|mep|hvac|ifc|iso[\s\-]?\d{4,5}|soa|qualibat|ospedale|hospital|bridge|ponte|tunnel|data\s*center|tragwerk|statik|fluides|cvc|ingegneria|ingénierie|engineering|progett|réalisations|projekte|karriere|recrutement|lavora\s+con\s+noi|direttore|geschäftsführer|managing\s+director)\b[^.!?\n]{0,120}",
    re.IGNORECASE,
)
_VOCAB_CLASSIFICATION_CACHE: Dict[Tuple[str, str], Tuple[List[str], List[str], List[str]]] = {}
_VOCAB_CACHE_MAX_SIZE = 512


def _build_section_aware_vocab_sample(body: str) -> str:
    """
    PHASE-02M-03 Mission 11: Preserve late-page, mid-page, and end-of-page
    engineering/project/certification/team evidence without full-body regex slowdown.
    - <= 4,000 chars: full body.
    - > 4,000 chars: head (1,500) + middle (1,000) + tail (1,500) + fast full-page
      signal-sentence scan (bounded to 1,500 chars).
    """
    if len(body) <= 4000:
        return body
    mid = len(body) // 2
    head = body[:1500]
    middle = body[max(0, mid - 500) : mid + 500]
    tail = body[-1500:]
    # Fast single-pass scan across the entire page for late/mid-page engineering signals
    sig_hits = []
    sig_chars = 0
    for m in _VOCAB_SIGNAL_SENTENCE_RE.finditer(body):
        frag = m.group(0).strip()
        if frag and frag not in head and frag not in tail:
            sig_hits.append(frag)
            sig_chars += len(frag)
            if sig_chars >= 1500:
                break
    parts = [head, middle, tail]
    if sig_hits:
        parts.append(" ".join(sig_hits))
    return "\n".join(parts)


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
    # Always verify against updated deterministic classify_page() so legacy misclassifications
    # (e.g., /chi-siamo titled "Team" stored as SERVICES) are corrected on read without recrawling.
    existing_pt = (getattr(page, "page_type", None) or "").upper()
    valid_cats = {c.value for c in PageCategory}
    recomputed = classify_page(url=url, title=title, cleaned_text=body)
    recomputed_cat = recomputed.category.value
    if existing_pt in valid_cats:
        if recomputed_cat in ("ABOUT_COMPANY", "TEAM", "CONTACT", "CAREERS", "LEGAL") and existing_pt != recomputed_cat:
            primary_cat = recomputed_cat
        else:
            primary_cat = existing_pt
    else:
        primary_cat = recomputed_cat

    labels: Set[str] = {primary_cat}
    path_low = (urllib.parse.urlsplit(url).path or "/").lower()

    # 2. VocabularyConsumerAdapter analysis strictly grounded in body content
    # Section-aware multi-window + full-page signal extraction + content/vocab-version cache (PHASE-02M-03)
    vocab_ver = str((intelligence_ctx.provenance or {}).get("vocabulary_version") or "1.0.0")
    body_fp = hashlib.sha256(body.encode("utf-8")).hexdigest()
    cache_key = (body_fp, vocab_ver)
    cached_v = _VOCAB_CLASSIFICATION_CACHE.get(cache_key)
    if cached_v is not None:
        matched_concepts, pybim_services, detected_languages = cached_v
    else:
        sample_text = _build_section_aware_vocab_sample(body)
        vocab_body = intelligence_ctx.vocab_adapter.analyze_for_page_selection(
            url="",
            title="",
            body_text=sample_text,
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
        if len(_VOCAB_CLASSIFICATION_CACHE) >= _VOCAB_CACHE_MAX_SIZE:
            _VOCAB_CLASSIFICATION_CACHE.clear()
        _VOCAB_CLASSIFICATION_CACHE[cache_key] = (matched_concepts, pybim_services, detected_languages)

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

def map_page_to_field_coverage(item: Dict[str, Any]) -> Tuple[Dict[str, str], Set[str]]:
    """
    Map a classified eligible page to 13-field evidence tiers & future 02D-02 categories.
    Distinguishes:
      - EXPLICIT_FACT (regex/structured anchor in body: email, phone, legal ID, cert, explicit address)
      - BODY_SUPPORTED_POTENTIAL (substantive body signals for the field)
      - URL_TITLE_POTENTIAL (weak URL/title hint only — never counted as body-supported coverage!)
    Fixes 02C-01 coverage inflation where company_name/official_website/priority_* were over-counted.
    """
    cls = item["classification"]
    labels = set(cls["labels"])
    anchors = cls["anchors"]
    body = item["body"]
    structured = getattr(item["page"], "structured_data", None) or []
    field_tiers: Dict[str, str] = {}
    qual_cats: Set[str] = set()

    # company_name: only when legal form or JSON-LD Organization.name appears in body/structured data
    has_org_ld = any(isinstance(s, dict) and s.get("name") for s in structured)
    if has_org_ld or _LEGAL_FORM_RE.search(body):
        field_tiers["company_name"] = "EXPLICIT_FACT" if has_org_ld else "BODY_SUPPORTED_POTENTIAL"
    elif getattr(item["page"], "title", None):
        field_tiers["company_name"] = "URL_TITLE_POTENTIAL"

    # official_website: URL_TITLE_POTENTIAL unless JSON-LD url or explicit domain appears in body
    has_url_ld = any(isinstance(s, dict) and s.get("url") for s in structured)
    if has_url_ld:
        field_tiers["official_website"] = "EXPLICIT_FACT"
    else:
        field_tiers["official_website"] = "URL_TITLE_POTENTIAL"

    if anchors["legal_ids"]:
        field_tiers["legal_identity"] = "EXPLICIT_FACT"
        qual_cats.add("company_type")
    elif _LEGAL_FORM_RE.search(body):
        field_tiers["legal_identity"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("company_type")

    if _ADDRESS_RE.search(body):
        field_tiers["geographic_location"] = "EXPLICIT_FACT"
    elif "CONTACT" in labels:
        field_tiers["geographic_location"] = "BODY_SUPPORTED_POTENTIAL"

    if anchors["phones"]:
        field_tiers["telephone_numbers"] = "EXPLICIT_FACT"
    if anchors["emails"]:
        field_tiers["contact_email_addresses"] = "EXPLICIT_FACT"

    if anchors["disciplines"] or len(cls["matched_concepts"]) >= 2:
        field_tiers["business_activities"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("engineering_disciplines")
        qual_cats.add("commercial_compatibility")
    elif "SERVICES" in labels and len(body) >= 120:
        field_tiers["business_activities"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("engineering_disciplines")

    if _LEADERSHIP_RE.search(body):
        field_tiers["responsible_person"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("scale_and_capacity")

    if ("ABOUT_COMPANY" in labels or "PROJECTS" in labels or "CERTIFICATIONS" in labels) and len(body) >= 100:
        field_tiers["descriptions_and_notes"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("company_type")

    if "CAREERS" in labels:
        field_tiers["job_advertisement_links"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("scale_and_capacity")

    if anchors["projects_and_clients"] or anchors["certifications"] or "CLIENTS_REFERENCES" in labels:
        field_tiers["other_links_and_references"] = "EXPLICIT_FACT" if (anchors["projects_and_clients"] or anchors["certifications"]) else "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("project_complexity")
    elif "PROJECTS" in labels:
        field_tiers["other_links_and_references"] = "BODY_SUPPORTED_POTENTIAL"
        qual_cats.add("project_complexity")

    # priority_level & priority_rationale require BOTH engineering/service AND project/scale/BIM context
    has_eng_context = bool(anchors["disciplines"] or cls["matched_concepts"])
    has_depth_context = bool(anchors["scale_signals"] or anchors["projects_and_clients"] or anchors["certifications"] or "PROJECTS" in labels or "BIM" in labels)
    if has_eng_context and has_depth_context:
        field_tiers["priority_level"] = "BODY_SUPPORTED_POTENTIAL"
        field_tiers["priority_rationale"] = "BODY_SUPPORTED_POTENTIAL"

    if anchors["scale_signals"]:
        qual_cats.add("scale_and_capacity")
    if "BIM" in labels:
        qual_cats.add("bim_maturity")
    if "REVIT" in labels:
        qual_cats.add("revit_digital_capabilities")

    return field_tiers, qual_cats


# ---------------------------------------------------------------------------
# 4. Intelligent Minimum-Sufficient Selection & Plan Provenance
# ---------------------------------------------------------------------------

def run_intelligent_page_selection(
    snapshot: Any,
    *,
    max_total_chars: int = 160_000,
    max_total_pages: int = 20,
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
        f_tiers, q_cov = map_page_to_field_coverage(item)
        item["field_tiers"] = f_tiers
        item["field_coverage"] = {
            k for k, tier in f_tiers.items() if tier in ("EXPLICIT_FACT", "BODY_SUPPORTED_POTENTIAL")
        }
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

    # Step 3: Recommended Greedy Marginal-Value Selection (always computed for reversibility!)
    recommended_items: List[Dict[str, Any]] = []
    remaining_pool = list(deduped_items)
    covered_fields: Set[str] = set()
    covered_qual_cats: Set[str] = set()
    seen_anchors: Set[str] = set()
    rec_chars = 0

    all_legal_ids: Set[str] = set()
    for it in deduped_items:
        all_legal_ids.update(it["classification"]["anchors"]["legal_ids"])
    legal_id_contradiction = len(all_legal_ids) > 1

    rec_omitted: Dict[str, str] = {}
    while remaining_pool and len(recommended_items) < max_total_pages:
        best_idx: Optional[int] = None
        best_score = -10_000.0
        best_reasons: List[str] = []

        for idx, it in enumerate(remaining_pool):
            cls = it["classification"]
            url = it["url"]
            new_fields = it["field_coverage"] - covered_fields
            new_qual = it["qual_coverage"] - covered_qual_cats
            new_anchors = _anchor_union(cls["anchors"]) - seen_anchors

            score = 0.0
            reasons: List[str] = []

            if url in force_inc:
                score += 1000.0
                reasons.append("operator_force_include")

            if new_fields:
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

            if cls["matched_concepts"]:
                score += min(25.0, len(cls["matched_concepts"]) * 5.0)
                reasons.append(f"concepts:{len(cls['matched_concepts'])}")
            if cls["pybim_service_ids"]:
                score += min(15.0, len(cls["pybim_service_ids"]) * 3.0)

            lbls = set(cls["labels"])
            if "SERVICES" in lbls or "ABOUT_COMPANY" in lbls or "CONTACT" in lbls:
                score += 10.0
            if "PROJECTS" in lbls or "CERTIFICATIONS" in lbls or "CAREERS" in lbls or "CLIENTS_REFERENCES" in lbls:
                score += 12.0

            if cls["is_privacy_boilerplate"]:
                score -= 45.0
                reasons.append("privacy_boilerplate_demoted")
            if cls["is_generic_news"]:
                score -= 35.0
                reasons.append("generic_news_demoted")

            if score > best_score or (score == best_score and best_idx is not None and url < remaining_pool[best_idx]["url"]):
                best_score = score
                best_idx = idx
                best_reasons = reasons

        if best_idx is None:
            break

        chosen = remaining_pool.pop(best_idx)
        p_len = len(chosen["body"])

        chosen_new_fields = chosen["field_coverage"] - covered_fields
        chosen_new_qual = chosen["qual_coverage"] - covered_qual_cats
        chosen_new_anchors = _anchor_union(chosen["classification"]["anchors"]) - seen_anchors
        chosen_primary = chosen["classification"]["primary_category"]
        is_distinct_core_page = (
            not chosen["classification"]["is_privacy_boilerplate"]
            and not chosen["classification"]["is_generic_news"]
            and (
                chosen_primary in ("SERVICES", "ABOUT_COMPANY", "CONTACT", "PROJECTS", "BIM_CAPABILITIES", "CAREERS", "TEAM")
                or p_len >= 1000
            )
        )
        has_marginal_value = bool(
            chosen_new_fields
            or chosen_new_qual
            or chosen_new_anchors
            or chosen["url"] in force_inc
            or is_distinct_core_page
            or (
                not chosen["classification"]["is_privacy_boilerplate"]
                and not chosen["classification"]["is_generic_news"]
                and best_score >= 25.0
            )
        )
        if stop_on_marginal_redundancy and recommended_items and not has_marginal_value:
            rec_omitted[chosen["url"]] = (
                "Redundant low-marginal-value page (minimum sufficient evidence already covered)"
            )
            continue

        if rec_chars + p_len > max_total_chars and recommended_items:
            rec_omitted[chosen["url"]] = f"Exceeded AI context character ceiling ({max_total_chars} chars)"
            continue

        chosen["selection_score"] = round(best_score, 2)
        chosen["contribution_reasons"] = best_reasons or ["core_evidence"]
        recommended_items.append(chosen)
        rec_chars += p_len
        covered_fields.update(chosen["field_coverage"])
        covered_qual_cats.update(chosen["qual_coverage"])
        seen_anchors.update(_anchor_union(chosen["classification"]["anchors"]))

    for leftover in remaining_pool:
        rec_omitted[leftover["url"]] = f"Exceeded max AI page selection limit ({max_total_pages} pages)"

    recommended_ev_ids = {it["page"].evidence_id for it in recommended_items}

    # Step 3B: Apply explicit operator manual selection if provided (strictly validated; zero silent adds/removes!)
    selection_mode = "AUTOMATIC"
    validation_errors: List[str] = []
    if overrides is not None and overrides.selected_evidence_ids is not None:
        selection_mode = overrides.selection_mode or "MANUAL_OVERRIDE"
        eligible_by_ev_id = {it["page"].evidence_id: it for it in eligible_items}
        selected_items: List[Dict[str, Any]] = []
        seen_manual_ids: Set[str] = set()
        current_chars = 0
        for ev_id in overrides.selected_evidence_ids:
            if ev_id in seen_manual_ids:
                continue
            seen_manual_ids.add(ev_id)
            if ev_id not in eligible_by_ev_id:
                validation_errors.append(
                    f"Evidence ID '{ev_id}' is not an AI-eligible page in snapshot '{getattr(snapshot, 'snapshot_id', '')}'."
                )
                continue
            it = eligible_by_ev_id[ev_id]
            it.setdefault("contribution_reasons", ["operator_manual_selection"])
            if "operator_manual_selection" not in it["contribution_reasons"]:
                it["contribution_reasons"] = ["operator_manual_selection"] + list(it["contribution_reasons"])
            selected_items.append(it)
            current_chars += len(it["body"])

        if len(selected_items) > max_total_pages:
            validation_errors.append(
                f"Manual selection ({len(selected_items)} pages) exceeds hard limit of {max_total_pages} pages."
            )
        if current_chars > max_total_chars:
            validation_errors.append(
                f"Manual selection ({current_chars} chars) exceeds hard character limit of {max_total_chars} chars."
            )

        selected_ev_id_set = {it["page"].evidence_id for it in selected_items}
        # Any eligible page not in manual selection is explicitly marked operator-excluded
        for it in eligible_items:
            if it["page"].evidence_id not in selected_ev_id_set:
                omitted_pages_reasons[it["url"]] = (
                    omitted_pages_reasons.get(it["url"]) or "Excluded by operator manual selection"
                )
            else:
                # Manually re-included page (e.g. previously omitted near-dup) is removed from omitted reasons
                omitted_pages_reasons.pop(it["url"], None)
    else:
        selected_items = recommended_items
        current_chars = rec_chars
        omitted_pages_reasons.update(rec_omitted)

    # Detect exact-duplicate body content inside selected_items (e.g., manual selection of www + non-www)
    manual_duplicate_warnings: List[Dict[str, Any]] = []
    seen_sel_hashes: Dict[str, Dict[str, Any]] = {}
    for it in selected_items:
        ch = it["content_hash"]
        if ch in seen_sel_hashes:
            first_it = seen_sel_hashes[ch]
            manual_duplicate_warnings.append({
                "evidence_id": it["page"].evidence_id,
                "url": it["url"],
                "duplicate_of_evidence_id": first_it["page"].evidence_id,
                "duplicate_of_url": first_it["url"],
                "content_hash": ch[:16],
                "warning": (
                    f"Exact duplicate body content with {first_it['page'].evidence_id} ({first_it['url']}); "
                    "body text will be deduplicated in AI prompt payload while preserving source provenance."
                ),
            })
        else:
            seen_sel_hashes[ch] = it

    selected_pages = [it["page"] for it in selected_items]
    selected_ev_ids_ordered = [it["page"].evidence_id for it in selected_items]
    selected_ev_id_set = set(selected_ev_ids_ordered)
    selected_category_counts: Dict[str, int] = {}
    covered_qual_cats_final: Set[str] = set()
    for it in selected_items:
        pc = it["classification"]["primary_category"]
        selected_category_counts[pc] = selected_category_counts.get(pc, 0) + 1
        covered_qual_cats_final.update(it["qual_coverage"])

    # Separate dedicated page-category coverage from semantic label signals (STAB-05B-R Section 19)
    discovered_label_counts: Dict[str, int] = {}
    for it in deduped_items:
        for lbl in (it["classification"].get("labels") or []):
            discovered_label_counts[lbl] = discovered_label_counts.get(lbl, 0) + 1

    missing_dedicated_categories = [
        cat for cat in ("SERVICES", "ABOUT_COMPANY", "CONTACT")
        if discovered_category_counts.get(cat, 0) == 0
    ]
    missing_mandatory = [
        cat for cat in ("SERVICES", "ABOUT_COMPANY", "CONTACT")
        if discovered_category_counts.get(cat, 0) == 0 and discovered_label_counts.get(cat, 0) == 0
    ]

    # Build 13-field coverage summary distinguishing EXPLICIT_FACT / BODY_SUPPORTED_POTENTIAL / URL_TITLE_POTENTIAL / OPERATOR_APPROVED / MISSING
    field_coverage_matrix: Dict[str, Dict[str, Any]] = {}
    for f_name in RESEARCH_13_FIELDS:
        explicit_urls = [it["url"] for it in selected_items if it["field_tiers"].get(f_name) == "EXPLICIT_FACT"]
        body_pot_urls = [it["url"] for it in selected_items if it["field_tiers"].get(f_name) == "BODY_SUPPORTED_POTENTIAL"]
        url_pot_urls = [it["url"] for it in selected_items if it["field_tiers"].get(f_name) == "URL_TITLE_POTENTIAL"]
        supporting_urls = explicit_urls + body_pot_urls
        if f_name == "legal_identity" and legal_id_contradiction:
            f_status = "CONTRADICTORY_POTENTIAL"
        elif f_name in approved_set:
            f_status = "OPERATOR_APPROVED"
        elif explicit_urls:
            f_status = "EXPLICIT_FACT"
        elif body_pot_urls:
            f_status = "BODY_SUPPORTED_POTENTIAL"
        elif url_pot_urls:
            f_status = "URL_TITLE_POTENTIAL"
        else:
            f_status = "MISSING"
        field_coverage_matrix[f_name] = {
            "status": f_status,
            "supporting_urls": supporting_urls or url_pot_urls,
            "is_body_supported": f_status in ("EXPLICIT_FACT", "BODY_SUPPORTED_POTENTIAL", "OPERATOR_APPROVED", "CONTRADICTORY_POTENTIAL"),
            "is_verified": f_name in approved_set,
        }

    missing_evidence_fields = [
        f for f, info in field_coverage_matrix.items() if not info["is_body_supported"]
    ]

    # Build duplicate lookup by URL from duplicate_groups so every row in all_pages_inspector exposes duplicate status
    dup_info_by_url: Dict[str, Dict[str, Any]] = {}
    for grp in duplicate_groups:
        rep_u = grp.get("representative_url")
        for d_item in (grp.get("duplicate_urls") or []):
            du = d_item.get("url")
            if du:
                dup_info_by_url[du] = {
                    "duplicate_status": "exact_duplicate" if d_item.get("kind") == "exact" else "near_duplicate",
                    "duplicate_of_url": rep_u,
                    "similarity": d_item.get("similarity", 1.0),
                }

    # Build full inspector list for Operator Selection UI (All / Selected / Omitted + expandable text preview)
    # MANDATORY: NEVER truncate by the 20-page AI selection limit; expose every retrieved page in snapshot.
    eligible_lookup_by_ev = {it["page"].evidence_id: it for it in eligible_items}
    all_pages_inspector: List[Dict[str, Any]] = []
    for p in snapshot.pages:
        p_url = p.resolved_url or p.requested_url
        it = eligible_lookup_by_ev.get(p.evidence_id)
        d_meta = dup_info_by_url.get(p_url) or {}
        if it is not None:
            is_sel = p.evidence_id in selected_ev_id_set
            b_len = len(it["body"])
            all_pages_inspector.append({
                "evidence_id": p.evidence_id,
                "url": p_url,
                "title": p.title or "Untitled",
                "is_ai_eligible": True,
                "is_selected": is_sel,
                "is_recommended": p.evidence_id in recommended_ev_ids,
                "retrieval_status": p.retrieval_status,
                "quality_status": it["quality"]["quality_status"],
                "duplicate_status": d_meta.get("duplicate_status") or "unique",
                "duplicate_of_url": d_meta.get("duplicate_of_url"),
                "content_fingerprint": it["content_hash"][:16],
                "category": it["classification"]["primary_category"],
                "labels": it["classification"]["labels"],
                "chars": b_len,
                "est_tokens": max(1, b_len // 4),
                "reason": ", ".join(it.get("contribution_reasons") or []) if is_sel else omitted_pages_reasons.get(p_url, "Omitted"),
                "unique_evidence_retained": it["unique_evidence_retained"],
                "text_preview": it["body"][:500],
            })
        else:
            q_info = assess_page_evidence_quality(p) if p.retrieval_status == "FETCH_SUCCESS" else {"quality_status": p.retrieval_status}
            all_pages_inspector.append({
                "evidence_id": p.evidence_id,
                "url": p_url,
                "title": p.title or "Untitled",
                "is_ai_eligible": False,
                "is_selected": False,
                "is_recommended": False,
                "retrieval_status": p.retrieval_status,
                "quality_status": q_info["quality_status"],
                "duplicate_status": d_meta.get("duplicate_status") or "unique",
                "duplicate_of_url": d_meta.get("duplicate_of_url"),
                "content_fingerprint": (p.body_content_sha256 or p.content_sha256 or "")[:16],
                "category": (p.page_type or "OTHER").upper(),
                "labels": [],
                "chars": len((p.cleaned_text or "").strip()),
                "est_tokens": 0,
                "reason": omitted_pages_reasons.get(p_url, f"Ineligible ({q_info['quality_status']})"),
                "unique_evidence_retained": [],
                "text_preview": (p.cleaned_text or "").strip()[:300],
            })

    # Deterministic selection plan fingerprint (provider-independent, for stale/tampered detection)
    plan_payload = {
        "policy_version": SELECTION_POLICY_VERSION,
        "selection_mode": selection_mode,
        "snapshot_id": getattr(snapshot, "snapshot_id", ""),
        "snapshot_checksum": getattr(snapshot, "content_checksum", ""),
        "knowledge_provenance": intel_ctx.provenance,
        "selected": [(it["page"].evidence_id, it["url"], it["content_hash"]) for it in selected_items],
    }
    plan_fingerprint = hashlib.sha256(
        str(sorted(plan_payload.items())).encode("utf-8")
    ).hexdigest()

    selection_metadata: Dict[str, Any] = {
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "selection_mode": selection_mode,
        "selection_plan_fingerprint": plan_fingerprint,
        "validation_errors": validation_errors,
        "is_valid_selection": len(validation_errors) == 0,
        "snapshot_id": getattr(snapshot, "snapshot_id", ""),
        "snapshot_checksum": getattr(snapshot, "content_checksum", ""),
        "knowledge_provenance": intel_ctx.provenance,
        "selected_evidence_ids": selected_ev_ids_ordered,
        "recommended_evidence_ids": sorted(recommended_ev_ids),
        "content_fingerprints": {it["page"].evidence_id: it["content_hash"] for it in selected_items},
        "total_snapshot_pages": len(snapshot.pages),
        "valid_pages_count": len(deduped_items),
        "eligible_pages_total": len(eligible_items),
        "selected_pages_count": len(selected_pages),
        "omitted_pages_count": len(omitted_pages_reasons),
        "selected_chars": current_chars,
        "discovered_category_counts": discovered_category_counts,
        "selected_category_counts": selected_category_counts,
        "discovered_label_counts": discovered_label_counts,
        "missing_dedicated_categories": missing_dedicated_categories,
        "missing_mandatory_categories": missing_mandatory,
        "manual_duplicate_warnings": manual_duplicate_warnings,
        "max_initial_pages": max_total_pages,
        "extraction_quality_summary": {
            "pages_retrieved": pages_retrieved,
            "usable_content_pages": len(deduped_items),
            "selected_usable_pages": len(selected_pages),
            "title_only_or_failed_pages": title_only_or_failed_pages,
            "valid_duplicate_pages": valid_duplicate_pages,
            "needs_recovery_pages": needs_recovery_pages,
            "actual_body_chars": current_chars,
            "quality_counts": quality_counts,
            "has_usable_content": len(selected_pages) > 0 and len(validation_errors) == 0,
        },
        "field_coverage_matrix": field_coverage_matrix,
        "covered_fields_count": sum(1 for v in field_coverage_matrix.values() if v["is_body_supported"]),
        "url_title_only_fields_count": sum(1 for v in field_coverage_matrix.values() if v["status"] == "URL_TITLE_POTENTIAL"),
        "missing_evidence_fields": missing_evidence_fields,
        "future_qualification_coverage": sorted(covered_qual_cats_final),
        "duplicate_groups": duplicate_groups,
        "all_pages_inspector": all_pages_inspector,
        "selected_pages_preview": [
            {
                "evidence_id": it["page"].evidence_id,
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


def validate_operator_selection_request(
    snapshot: Any,
    selected_evidence_ids: List[str],
    *,
    max_total_pages: int = 20,
    max_total_chars: int = 160_000,
) -> Tuple[bool, List[str]]:
    """
    Strictly validate an operator's manual page selection against the snapshot.
    Blocks: unknown evidence IDs, external URLs, TITLE_ONLY/EMPTY_BODY/FETCH_FAILED
    pages, and hard page/character ceilings.
    """
    errors: List[str] = []
    pages_by_ev = {p.evidence_id: p for p in snapshot.pages}
    seen: Set[str] = set()
    total_chars = 0

    for raw_id in selected_evidence_ids:
        ev_id = str(raw_id or "").strip()
        if not ev_id or ev_id in seen:
            continue
        seen.add(ev_id)
        if ev_id.startswith(("http://", "https://")) or ev_id not in pages_by_ev:
            errors.append(f"Invalid or external evidence identifier rejected: '{ev_id}'.")
            continue
        p = pages_by_ev[ev_id]
        if p.retrieval_status != "FETCH_SUCCESS":
            errors.append(f"Page '{ev_id}' cannot be selected: retrieval status is {p.retrieval_status}.")
            continue
        q = assess_page_evidence_quality(p)
        if not q.get("is_ai_eligible"):
            errors.append(f"Page '{ev_id}' cannot be selected: extraction quality is {q['quality_status']}.")
            continue
        total_chars += len((p.cleaned_text or "").strip())

    if len(seen) > max_total_pages:
        errors.append(f"Selected page count ({len(seen)}) exceeds hard limit of {max_total_pages} pages.")
    if total_chars > max_total_chars:
        errors.append(f"Selected content size ({total_chars} chars) exceeds hard limit of {max_total_chars} chars.")

    return len(errors) == 0, errors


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
