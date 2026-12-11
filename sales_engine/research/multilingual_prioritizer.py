"""
sales_engine/research/multilingual_prioritizer.py
PHASE-02B-04: Multilingual Crawl Relevance & Deterministic Frontier Prioritization.

Runtime Call Chain:
  WebsiteCrawlerV2.crawl_website()
    -> resolve_frozen_crawl_context(knowledge_session / KnowledgeContextCoordinator)
      -> FrozenKnowledgeSession.get_crawler_context() -> CrawlerKnowledgeContext
      -> VocabularyConsumerAdapter(knowledge_session)
    -> score_frontier_url_intelligently(...)
      -> VocabularyConsumerAdapter.analyze_for_page_selection(url, title, body_text)
      -> deterministic multilingual IT/EN/DE/FR/NL + pyBIM service/concept + anti-boilerplate scoring
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.knowledge.vocabulary.matcher import CANONICAL_CONCEPTS, VocabularyConsumerAdapter
from sales_engine.knowledge.vocabulary.models import VOCABULARY_VERSION


# Multilingual high-value path/slug signals (IT / EN / DE / FR / NL) — NO BIM keyword required!
_HIGH_VALUE_PATTERNS: Dict[str, Tuple[int, re.Pattern]] = {
    "services": (
        28,
        re.compile(
            r"(?:serviz|service|leistungen|kompetenzen|prestations|metiers|activites|diensten|expertise|ingegneria|ingenierie|engineering)",
            re.IGNORECASE,
        ),
    ),
    "bim_mep_structural": (
        24,
        re.compile(
            r"(?:bim|revit|mep|hvac|impiant|struttur|tragwerk|tga|fluides|cvc|génie[\-\s]?civil|bouwkunde|installatietechniek|digital[\-\s]?twin|ifc)",
            re.IGNORECASE,
        ),
    ),
    "about_identity": (
        22,
        re.compile(
            r"(?:chi[\-\s_]?siamo|azienda|about|company|profilo|agence|qui[\-\s]?sommes[\-\s]?nous|societe|ueber[\-\s]?uns|unternehmen|over[\-\s]?ons|bedrijf)",
            re.IGNORECASE,
        ),
    ),
    "contact": (
        22,
        re.compile(
            r"(?:contatt|contact|kontakt|nous[\-\s]?contacter|sede|dove[\-\s]?siamo|standort|vestiging)",
            re.IGNORECASE,
        ),
    ),
    "projects_references": (
        18,
        re.compile(
            r"(?:progett|project|portfolio|realizzazion|realisations|references|projekte|referenzen|projecten|opere|case[\-\s]?stud)",
            re.IGNORECASE,
        ),
    ),
    "certifications": (
        16,
        re.compile(
            r"(?:certificaz|certif|iso[\-\s]?9001|iso[\-\s]?19650|qualibat|soa|accredit|quality|qualite|qualitaet)",
            re.IGNORECASE,
        ),
    ),
    "team_careers": (
        14,
        re.compile(
            r"(?:team|equipe|squadra|lavora[\-\s]?con[\-\s]?noi|career|karriere|stellen|recrutement|emploi|vacatures|werken[\-\s]?bij)",
            re.IGNORECASE,
        ),
    ),
}

# Boilerplate / low-value patterns (demoted, never discarding unique legal/contact facts)
_LOW_VALUE_PATTERNS = re.compile(
    r"(?:/tag/|/tags/|/author/|/category/|/archive/|/page/\d+|/privacy|/cookie|/cookies|/gdpr|/termini|/terms|/disclaimer|/sitemap|/wp-content/|/feed/)",
    re.IGNORECASE,
)

# General news vs technical news distinction
_GENERAL_NEWS_RE = re.compile(r"(?:/news/|/blog/|/actualites/|/aktuelles/|/nieuws/|/notizie/|/press/)", re.IGNORECASE)
_TECHNICAL_SIGNAL_RE = re.compile(
    r"(?:bim|revit|mep|hvac|struttur|progett|infrastrutt|ospedal|bridge|tunnel|iso[\-\s]?19650|ifc|cad|engineering|ingegneria|ingenierie|tragwerk)",
    re.IGNORECASE,
)

# Repeated geographic service slug pattern (e.g., /servizi-milano, /impianti-bergamo)
_GEO_SERVICE_SLUG_RE = re.compile(
    r"/(?:servizi|impianti|services|prestations|leistungen)[\-_][a-z]{3,20}(?:[\-_][a-z]{2,20})?/?$",
    re.IGNORECASE,
)


@dataclass
class FrozenCrawlIntelligenceContext:
    """Single frozen knowledge + vocabulary bundle resolved once per crawl execution."""
    vocab_adapter: VocabularyConsumerAdapter
    crawler_knowledge_context: Optional[Any] = None
    provenance: Dict[str, Any] = field(default_factory=dict)


def resolve_frozen_crawl_context(
    *,
    knowledge_session: Optional[Any] = None,
    knowledge_coordinator: Optional[Any] = None,
    knowledge_context: Optional[Any] = None,
    existing_provenance: Optional[Dict[str, Any]] = None,
) -> FrozenCrawlIntelligenceContext:
    """
    Resolve ONE frozen Knowledge + Vocabulary context per crawl execution.
    Zero per-page or per-company redundant refreshes.
    """
    crawler_ctx = knowledge_context
    session = knowledge_session

    if session is None and knowledge_coordinator is not None and hasattr(knowledge_coordinator, "create_frozen_session"):
        try:
            session = knowledge_coordinator.create_frozen_session()
        except Exception:
            session = None

    if crawler_ctx is None and session is not None and hasattr(session, "get_crawler_context"):
        try:
            crawler_ctx = session.get_crawler_context()
        except Exception:
            crawler_ctx = None

    vocab_adapter = VocabularyConsumerAdapter(knowledge_session=session)

    prov: Dict[str, Any] = dict(existing_provenance or {})
    if crawler_ctx is not None and hasattr(crawler_ctx, "provenance"):
        p_obj = crawler_ctx.provenance
        prov.update(p_obj.model_dump() if hasattr(p_obj, "model_dump") else dict(p_obj))
    elif isinstance(crawler_ctx, dict) and isinstance(crawler_ctx.get("provenance"), dict):
        prov.update(crawler_ctx["provenance"])

    prov.setdefault("vocabulary_version", VOCABULARY_VERSION)
    prov.setdefault("vocabulary_concept_count", len(CANONICAL_CONCEPTS))
    prov["runtime_wired"] = True

    return FrozenCrawlIntelligenceContext(
        vocab_adapter=vocab_adapter,
        crawler_knowledge_context=crawler_ctx,
        provenance=prov,
    )


def score_frontier_url_intelligently(
    *,
    url: str,
    page_type: str,
    depth: int,
    intelligence_ctx: FrozenCrawlIntelligenceContext,
    anchor_text: Optional[str] = None,
    title: Optional[str] = None,
    parent_url: Optional[str] = None,
    headings: Optional[Sequence[str]] = None,
    body_excerpt: Optional[str] = None,
    missing_categories: Optional[Set[str]] = None,
    existing_geo_service_count: int = 0,
) -> Tuple[int, Dict[str, Any]]:
    """
    Deterministic multilingual frontier prioritization using:
    - VocabularyConsumerAdapter (55 canonical concepts across IT/EN/DE/FR/NL)
    - CrawlerKnowledgeContext (approved pyBIM disciplines/services)
    - URL paths, anchor text, titles, headings, parent context, missing categories
    - Boilerplate & repeated geographic-service demotion without starvation
    - No BIM-keyword requirement for engineering relevance
    """
    parsed = urllib.parse.urlsplit(url or "")
    path = (parsed.path or "/").lower()
    combined_signal_text = " ".join(
        p for p in [anchor_text or "", title or "", " ".join(headings or []), (body_excerpt or "")[:600]] if p
    )

    score = 40
    reasons: List[str] = []

    # Homepage anchor
    if path in ("", "/"):
        score = 100
        reasons.append("homepage")

    # 1. Multilingual high-value structural & engineering categories (no BIM required)
    for label, (boost, pat) in _HIGH_VALUE_PATTERNS.items():
        if pat.search(path) or (combined_signal_text and pat.search(combined_signal_text)):
            score += boost
            reasons.append(f"category:{label}")

    # 2. Live VocabularyConsumerAdapter semantic concept matching (IT/EN/DE/FR/NL)
    vocab_res = intelligence_ctx.vocab_adapter.analyze_for_page_selection(
        url=url,
        title=title or anchor_text or "",
        body_text=combined_signal_text,
    )
    matched_concepts = sorted({m.concept_id for m in (vocab_res.matches or [])})
    matched_services = sorted({
        ms.service_id for ms in (getattr(vocab_res, "mapped_services", None) or []) if getattr(ms, "service_id", None)
    })
    detected_langs = sorted(
        set(
            getattr(vocab_res, "detected_languages", None)
            or [getattr(m, "language", "") for m in (vocab_res.matches or []) if getattr(m, "language", None)]
        )
    )

    if matched_concepts:
        concept_boost = min(30, len(matched_concepts) * 8)
        score += concept_boost
        reasons.append(f"vocab_concepts:{len(matched_concepts)}")
    if matched_services:
        svc_boost = min(20, len(matched_services) * 5)
        score += svc_boost
        reasons.append(f"pybim_services:{len(matched_services)}")

    # 3. Missing evidence category boost (avoid starvation of Projects, Certifications, Contact, About)
    pt_upper = (page_type or "OTHER").upper()
    if missing_categories and pt_upper in missing_categories:
        score += 15
        reasons.append(f"missing_category:{pt_upper}")

    # 4. Technical news vs general news
    if _GENERAL_NEWS_RE.search(path):
        if _TECHNICAL_SIGNAL_RE.search(path) or _TECHNICAL_SIGNAL_RE.search(combined_signal_text) or matched_concepts:
            score += 8
            reasons.append("technical_news")
        else:
            score -= 20
            reasons.append("general_news_demoted")

    # 5. Demote boilerplate (privacy/cookie/tag/author/archive) without starving legal/contact facts
    if _LOW_VALUE_PATTERNS.search(path):
        score -= 30
        reasons.append("boilerplate_demoted")

    # 6. Demote repeated geographic service pages (e.g. Proget Impianti pattern) once >= 3 exist
    if existing_geo_service_count >= 3 and _GEO_SERVICE_SLUG_RE.search(path):
        score -= 22
        reasons.append("repeated_geo_service_demoted")

    # 7. Depth decay with deterministic floor (prevents starvation of deeper useful URLs)
    score -= min(25, max(0, int(depth)) * 6)
    final_score = max(5, min(150, int(score)))

    return final_score, {
        "score": final_score,
        "matched_concepts": matched_concepts,
        "matched_service_ids": matched_services,
        "detected_languages": detected_langs,
        "reasons": reasons,
    }
