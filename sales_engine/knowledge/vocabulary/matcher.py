from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

from sales_engine.knowledge.context_coordinator import FrozenKnowledgeSession
from sales_engine.knowledge.vocabulary.models import (
    REGIONAL_LANGUAGE_ALIASES,
    VOCABULARY_VERSION,
    CanonicalConcept,
    ConceptMatchResult,
    MappedServiceRelevance,
    MatchType,
    SourceFieldType,
    VocabularyAnalysisResult,
)
from sales_engine.knowledge.vocabulary.registry import (
    CANONICAL_CONCEPTS,
    VOCABULARY_CHECKSUM,
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:\b(?:no|senza|without|ohne|kein(?:e|en|er)?|sans|zonder|niet|non\s+(?:usa|usiamo|utilizza|utilizziamo|offre|offriamo|supporta))\b)\s*$",
    re.IGNORECASE,
)

_COMPOUND_MIN_LEN = 7


def fold_accents(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text or "")
    decomposed = unicodedata.normalize("NFKD", nfkc)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_for_matching(text: str) -> str:
    folded = fold_accents(text).lower()
    # Replace apostrophes and hyphens with spaces for multi-word / slug matching
    cleaned = re.sub(r"['’`\-_/]+", " ", folded)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_url_slug(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url) if "://" in url else urlparse(f"https://example.local/{url.lstrip('/')}")
    path = parsed.path or url
    return normalize_for_matching(path)


def normalize_language_code(lang: Optional[str]) -> str:
    if not lang:
        return "unknown"
    raw = lang.strip().lower().replace("_", "-")
    if raw in REGIONAL_LANGUAGE_ALIASES:
        return REGIONAL_LANGUAGE_ALIASES[raw]
    base = raw.split("-", 1)[0]
    if base in ("it", "en", "de", "fr", "nl"):
        return base
    return raw or "unknown"


def _iter_concept_patterns(concept: CanonicalConcept) -> List[Tuple[str, str, MatchType]]:
    """Return list of (normalized_term, lang_hint, match_type)."""
    out: List[Tuple[str, str, MatchType]] = []
    for lang, terms in concept.terms_by_lang.items():
        for t in terms:
            nt = normalize_for_matching(t)
            if nt:
                mt: MatchType = "multi_word_phrase" if " " in nt else "exact_term"
                out.append((nt, lang, mt))
    for lang, syns in concept.synonyms_by_lang.items():
        for s in syns:
            ns = normalize_for_matching(s)
            if ns:
                out.append((ns, lang, "synonym"))
    for lang, phs in concept.multi_word_expressions.items():
        for p in phs:
            np = normalize_for_matching(p)
            if np:
                out.append((np, lang, "multi_word_phrase"))
    for abbr in concept.abbreviations:
        na = normalize_for_matching(abbr)
        if na:
            out.append((na, "unknown", "abbreviation"))
    return out


def _find_term_match(norm_text: str, term: str, *, allow_compound: bool) -> Optional[re.Match[str]]:
    if not norm_text or not term:
        return None
    # Safe word-boundary match
    pat = re.compile(rf"\b{re.escape(term)}\b")
    m = pat.search(norm_text)
    if m:
        return m
    # Simple plural tolerance (e.g., impianti/impianto, progetti/progetto, gebouwen)
    if " " not in term and len(term) >= 5:
        if term.endswith(("o", "a", "e")):
            stem = term[:-1]
            m2 = re.compile(rf"\b{re.escape(stem)}[aeio]\b").search(norm_text)
            if m2:
                return m2
        m3 = re.compile(rf"\b{re.escape(term)}(?:s|es|en|n)\b").search(norm_text)
        if m3:
            return m3
    # German/Dutch compound token matching ONLY for long (>=7 char) single technical tokens
    if allow_compound and " " not in term and len(term) >= _COMPOUND_MIN_LEN:
        m4 = re.compile(rf"\b[a-z]*{re.escape(term)}[a-z]*\b").search(norm_text)
        if m4:
            return m4
    return None


def match_concepts(
    *,
    body_text: str = "",
    title: str = "",
    url: str = "",
    headings: Sequence[str] = (),
    language_hint: Optional[str] = None,
    concepts: Sequence[CanonicalConcept] = CANONICAL_CONCEPTS,
) -> Tuple[List[ConceptMatchResult], List[ConceptMatchResult], List[str]]:
    """
    Deterministically match canonical multilingual concepts across body, title, headings, and URL slug.
    Zero external or paid API calls. Never infers language solely from domain TLD or country.
    Returns (positive_matches, negated_matches, detected_languages).
    """
    fields: List[Tuple[SourceFieldType, str, str]] = []
    if body_text and body_text.strip():
        fields.append(("body", body_text, normalize_for_matching(body_text)))
    if headings:
        h_raw = " ".join(h for h in headings if h)
        if h_raw.strip():
            fields.append(("heading", h_raw, normalize_for_matching(h_raw)))
    if title and title.strip():
        fields.append(("title", title, normalize_for_matching(title)))
    if url and url.strip():
        slug = normalize_url_slug(url)
        if slug:
            fields.append(("url_slug", url, slug))

    all_norm = " ".join(nf for _, _, nf in fields)
    pos_matches: List[ConceptMatchResult] = []
    neg_matches: List[ConceptMatchResult] = []
    detected_langs: Set[str] = set()
    seen_keys: Set[Tuple[str, SourceFieldType, bool]] = set()

    norm_hint = normalize_language_code(language_hint) if language_hint else None
    if norm_hint and norm_hint != "unknown":
        detected_langs.add(norm_hint)

    for concept in concepts:
        ambig_set = {normalize_for_matching(a) for a in concept.ambiguous_terms}
        pos_ctx = [normalize_for_matching(p) for p in concept.positive_context]
        neg_ctx = [normalize_for_matching(n) for n in concept.negative_context]

        has_pos_ctx = any(_find_term_match(all_norm, p, allow_compound=False) for p in pos_ctx if p)
        has_neg_ctx = any(_find_term_match(all_norm, n, allow_compound=False) for n in neg_ctx if n)

        patterns = _iter_concept_patterns(concept)
        # Prefer longer phrases first
        patterns.sort(key=lambda item: -len(item[0]))

        for src_field, raw_src, norm_src in fields:
            is_title_or_url = src_field in ("title", "url_slug")
            for term, lang_tag, mtype in patterns:
                allow_comp = (src_field != "url_slug") and (mtype == "exact_term")
                m = _find_term_match(norm_src, term, allow_compound=allow_comp)
                if not m:
                    continue

                is_ambig = term in ambig_set and not has_pos_ctx
                prefix_window = norm_src[max(0, m.start() - 32) : m.start()]
                is_negated = bool(_NEGATION_PREFIX_RE.search(prefix_window)) or has_neg_ctx

                # Check if compound match happened
                eff_mtype: MatchType = (
                    "url_slug_token"
                    if src_field == "url_slug"
                    else ("compound_token" if m.group(0) != term and mtype == "exact_term" else mtype)
                )

                dedup_key = (concept.concept_id, src_field, is_negated)
                if dedup_key in seen_keys:
                    break
                seen_keys.add(dedup_key)

                if lang_tag != "unknown":
                    detected_langs.add(lang_tag)

                strength = concept.default_evidence_strength
                if is_ambig or is_title_or_url:
                    strength = "weak" if is_ambig else ("moderate" if strength == "strong" else "weak")

                rec = ConceptMatchResult(
                    concept_id=concept.concept_id,
                    category=concept.category,
                    matched_text=m.group(0),
                    source_field=src_field,
                    detected_language=lang_tag if lang_tag != "unknown" else (norm_hint or "unknown"),
                    language_uncertain=(lang_tag == "unknown"),
                    match_type=eff_mtype,
                    evidence_strength=strength,
                    negated=is_negated,
                    ambiguous=is_ambig,
                    is_title_or_url_only=is_title_or_url,
                    relevant_service_ids=list(concept.relevant_service_ids),
                    page_category=concept.page_category,
                    vocabulary_version=VOCABULARY_VERSION,
                )
                if is_negated:
                    neg_matches.append(rec)
                else:
                    pos_matches.append(rec)
                break

    return pos_matches, neg_matches, sorted(detected_langs)


def map_concepts_to_pybim_services(
    matches: Sequence[ConceptMatchResult],
    knowledge_session: Optional[FrozenKnowledgeSession] = None,
) -> List[MappedServiceRelevance]:
    """
    Map matched engineering concepts to canonical pyBIM service IDs while strictly
    checking commercial approval status from FrozenKnowledgeSession.
    """
    concept_map: Dict[str, List[str]] = {}
    for m in matches:
        if m.negated or m.ambiguous:
            continue
        for sid in m.relevant_service_ids:
            concept_map.setdefault(sid, [])
            if m.concept_id not in concept_map[sid]:
                concept_map[sid].append(m.concept_id)

    if not concept_map:
        return []

    results: List[MappedServiceRelevance] = []
    if knowledge_session is None:
        for sid in sorted(concept_map.keys()):
            results.append(
                MappedServiceRelevance(
                    service_id=sid,
                    technical_relevance=True,
                    commercial_state="needs_human_review",
                    approval_decision="unverified_no_session",
                    is_unconditional_offer=False,
                    matched_concept_ids=concept_map[sid],
                )
            )
        return results

    svc_by_id = {s.service_id: s for s in knowledge_session.snapshot.services}
    for sid in sorted(concept_map.keys()):
        svc = svc_by_id.get(sid)
        if svc is None:
            results.append(
                MappedServiceRelevance(
                    service_id=sid,
                    technical_relevance=True,
                    commercial_state="withdrawn",
                    approval_decision="withdrawn",
                    is_unconditional_offer=False,
                    matched_concept_ids=concept_map[sid],
                )
            )
            continue
        _, eff_dec, comm_state, is_uncond = knowledge_session._effective_service_approval(svc)
        results.append(
            MappedServiceRelevance(
                service_id=sid,
                technical_relevance=True,
                commercial_state=comm_state,
                approval_decision=eff_dec,
                is_unconditional_offer=is_uncond,
                matched_concept_ids=concept_map[sid],
            )
        )
    return results


def analyze_text_with_vocabulary(
    *,
    body_text: str = "",
    title: str = "",
    url: str = "",
    headings: Sequence[str] = (),
    language_hint: Optional[str] = None,
    knowledge_session: Optional[FrozenKnowledgeSession] = None,
) -> VocabularyAnalysisResult:
    pos, neg, langs = match_concepts(
        body_text=body_text,
        title=title,
        url=url,
        headings=headings,
        language_hint=language_hint,
    )
    has_body = bool(body_text and body_text.strip() and normalize_for_matching(body_text) != normalize_for_matching(title))
    title_or_url_only = not has_body and (bool(pos) or bool(neg))
    page_cats = sorted({m.page_category for m in pos if m.page_category})
    mapped_svcs = map_concepts_to_pybim_services(pos, knowledge_session=knowledge_session)
    kb_prov = (
        knowledge_session.build_provenance(relevant_service_ids=[s.service_id for s in mapped_svcs]).model_dump()
        if knowledge_session is not None
        else None
    )
    return VocabularyAnalysisResult(
        vocabulary_version=VOCABULARY_VERSION,
        vocabulary_checksum=VOCABULARY_CHECKSUM,
        detected_languages=langs if langs else ["unknown"],
        is_mixed_language=len(langs) > 1,
        has_meaningful_body_evidence=has_body,
        is_title_or_url_only_evidence=title_or_url_only,
        matches=pos,
        negated_matches=neg,
        page_categories=page_cats,
        mapped_services=mapped_svcs,
        knowledge_provenance=kb_prov,
    )


class VocabularyConsumerAdapter:
    """
    Shared vocabulary access adapter for Phase 2 consumers.
    Explicitly distinguishes prepared-only contracts from active runtime callers.
    """

    def __init__(self, knowledge_session: Optional[FrozenKnowledgeSession] = None):
        self.knowledge_session = knowledge_session

    def get_consumer_readiness(self) -> Dict[str, Dict[str, Any]]:
        return {
            "discovery_query_building": {"runtime_integrated": False, "prepared_contract": True},
            "strategic_relevance_scoring": {"runtime_integrated": False, "prepared_contract": True},
            "crawler_url_prioritization": {"runtime_integrated": False, "prepared_contract": True},
            "content_classification": {"runtime_integrated": False, "prepared_contract": True},
            "intelligent_page_selection": {"runtime_integrated": False, "prepared_contract": True},
            "research_evidence_extraction": {"runtime_integrated": False, "prepared_contract": True},
            "company_qualification": {"runtime_integrated": False, "prepared_contract": True},
        }

    def analyze_for_page_selection(self, *, body_text: str = "", title: str = "", url: str = "") -> VocabularyAnalysisResult:
        return analyze_text_with_vocabulary(
            body_text=body_text,
            title=title,
            url=url,
            knowledge_session=self.knowledge_session,
        )

    def get_multilingual_terms_for_category(self, category: str, languages: Sequence[str] = ("it", "en", "de", "fr", "nl")) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {normalize_language_code(l): [] for l in languages}
        for c in CANONICAL_CONCEPTS:
            if c.category != category:
                continue
            for l in out:
                for t in c.terms_by_lang.get(l, []):
                    if t not in out[l]:
                        out[l].append(t)
        return out
