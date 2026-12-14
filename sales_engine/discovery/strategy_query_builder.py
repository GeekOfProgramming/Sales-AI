"""
sales_engine/discovery/strategy_query_builder.py
PHASE-02A-04: Deterministic Strategy-Driven Brave Query Planner.

Reuses DiscoveryScope, DiscoveryStrategyProfile, CATEGORY_PRESETS,
REGIONAL_MARKET_SETTINGS, and STANDARD_NEGATIVE_TERMS to build a
bounded, deduplicated, multilingual query plan across 5 commercial intent
groups without executing any network or paid API requests.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.discovery.presets import (
    CATEGORY_PRESETS,
    REGIONAL_MARKET_SETTINGS,
    STANDARD_NEGATIVE_TERMS,
    get_regional_settings,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge.vocabulary import (
    VOCABULARY_CHECKSUM,
    VOCABULARY_VERSION,
    match_concepts,
)

QUERY_INTENT_GROUPS: Tuple[str, ...] = (
    "potential_engineering_customers",
    "technical_bim_partners",
    "project_engineering_demand",
    "digital_engineering_automation",
    "bim_recruitment_signals",
)

_LANGUAGE_NEGATIVE_TERMS: Dict[str, List[str]] = {
    "it": ["-corso", "-master", "-universita"],
    "de": ["-kurs", "-studium", "-universitat"],
    "en": ["-course", "-tutorial", "-university"],
    "fr": ["-cours", "-formation", "-universite"],
    "nl": ["-cursus", "-opleiding", "-universiteit"],
}

_MULTILINGUAL_TEMPLATES: Dict[str, Dict[str, List[str]]] = {
    "it": {
        "potential_engineering_customers": [
            "progettazione impianti MEP Revit BIM",
            "studio di architettura progettazione BIM",
            "progettazione strutturale ingegneria BIM",
            "impresa generale costruzioni infrastrutture BIM",
        ],
        "technical_bim_partners": [
            "societa ingegneria BIM coordination IFC",
            "modellazione BIM Revit model checking",
        ],
        "project_engineering_demand": [
            "appalto progettazione BIM supporto tecnico",
            "subappalto modellazione BIM Revit MEP",
        ],
        "digital_engineering_automation": [
            "automazione Revit API Dynamo pyRevit BIM",
            "ingegneria digitale computational BIM",
        ],
        "bim_recruitment_signals": [
            "ricerca BIM Coordinator Revit MEP",
            "lavora con noi BIM Specialist strutturale",
        ],
    },
    "de": {
        "potential_engineering_customers": [
            "TGA Planung MEP Revit BIM Ingenieurburo",
            "Architekturburo BIM Planung Revit",
            "Tragwerksplanung Statik BIM Ingenieure",
            "Bauunternehmen Generalunternehmer Infrastruktur BIM",
        ],
        "technical_bim_partners": [
            "BIM Koordination openBIM IFC Modellprufung",
            "BIM Dienstleister Revit Modellierung",
        ],
        "project_engineering_demand": [
            "Ausschreibung BIM Planung Unterstutzung",
            "BIM Projektunterstutzung Revit TGA",
        ],
        "digital_engineering_automation": [
            "Revit API Dynamo Automatisierung BIM",
            "Digital Engineering Computational BIM",
        ],
        "bim_recruitment_signals": [
            "BIM Koordinator Revit Stellenangebot",
            "BIM Manager Karriere Ingenieurburo",
        ],
    },
    "en": {
        "potential_engineering_customers": [
            "MEP engineering consultancy Revit BIM design",
            "architecture practice BIM modeling Revit",
            "structural engineering firm BIM coordination",
            "general contractor infrastructure BIM delivery",
        ],
        "technical_bim_partners": [
            "BIM engineering services clash detection IFC",
            "BIM coordination openBIM model checking",
        ],
        "project_engineering_demand": [
            "BIM outsourcing overflow Revit modeling",
            "BIM tender engineering design support",
        ],
        "digital_engineering_automation": [
            "Revit API Dynamo pyRevit automation",
            "digital engineering computational BIM",
        ],
        "bim_recruitment_signals": [
            "hiring BIM Coordinator Revit MEP",
            "careers BIM Specialist structural",
        ],
    },
    "fr": {
        "potential_engineering_customers": [
            "bureau etudes fluides CVC Revit BIM",
            "agence architecture maquette BIM Revit",
            "ingenierie structure BIM coordination",
        ],
        "technical_bim_partners": [
            "coordination BIM synthese IFC openBIM",
        ],
        "project_engineering_demand": [
            "sous-traitance BIM modelisation Revit",
        ],
        "digital_engineering_automation": [
            "automatisation Revit API Dynamo BIM",
        ],
        "bim_recruitment_signals": [
            "recrutement coordinateur BIM Revit",
        ],
    },
    "nl": {
        "potential_engineering_customers": [
            "installatietechniek MEP Revit BIM ingenieursbureau",
            "architectenbureau BIM modellering Revit",
            "constructietechniek BIM coordinatie IFC",
        ],
        "technical_bim_partners": [
            "BIM coordinatie openBIM IFC clash detectie",
            "BIM modellering Revit uitbesteding",
        ],
        "project_engineering_demand": [
            "aanbesteding BIM modellering ondersteuning",
            "BIM capaciteitsondersteuning Revit installatietechniek",
        ],
        "digital_engineering_automation": [
            "Revit API Dynamo automatisering BIM",
            "digital engineering computational BIM",
        ],
        "bim_recruitment_signals": [
            "vacature BIM Coordinator Revit",
            "werken bij BIM Modelleur ingenieursbureau",
        ],
    },
}


@dataclass
class PlannedStrategyQuery:
    query: str
    intent_group: str
    market: str
    country_code: str
    language: str
    strategy_id: str
    strategy_version: int
    priority: int
    canonical_concepts: List[str] = field(default_factory=list)
    target_industry: str = ""
    negative_terms: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class StrategyQueryPlan:
    strategy_id: str
    strategy_version: int
    scope_id: Optional[str]
    max_queries_budget: int
    dry_run: bool
    queries: List[PlannedStrategyQuery] = field(default_factory=list)
    deduplicated_count: int = 0
    knowledge_provenance: Optional[Dict[str, Any]] = None
    vocabulary_version: str = VOCABULARY_VERSION
    vocabulary_checksum: str = VOCABULARY_CHECKSUM
    preview_fingerprint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out = {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "scope_id": self.scope_id,
            "max_queries_budget": self.max_queries_budget,
            "dry_run": self.dry_run,
            "total_queries": len(self.queries),
            "deduplicated_count": self.deduplicated_count,
            "vocabulary_version": self.vocabulary_version,
            "vocabulary_checksum": self.vocabulary_checksum,
            "preview_fingerprint": self.preview_fingerprint,
            "queries": [q.to_dict() for q in self.queries],
        }
        if self.knowledge_provenance is not None:
            out["knowledge_provenance"] = self.knowledge_provenance
        return out


def _token_signature(query: str) -> Set[str]:
    tokens = re.findall(r"[a-z0-9]+", query.lower())
    return {t for t in tokens if len(t) > 2 and not t.startswith("-")}


def _is_near_duplicate(sig: Set[str], seen_sigs: Sequence[Set[str]], threshold: float = 0.8) -> bool:
    if not sig:
        return True
    for existing in seen_sigs:
        if sig == existing:
            return True
        union = sig | existing
        if union and (len(sig & existing) / len(union)) >= threshold:
            return True
    return False


def build_strategy_query_plan(
    *,
    strategy: DiscoveryStrategyProfile,
    markets: Sequence[str],
    languages: Optional[Sequence[str]] = None,
    excluded_keywords: Optional[Sequence[str]] = None,
    company_name_keywords: Optional[Sequence[str]] = None,
    max_queries: int = 10,
    scope_id: Optional[str] = None,
    dry_run: bool = True,
    include_optional_negatives: bool = True,
    knowledge_context: Optional[Dict[str, Any]] = None,
) -> StrategyQueryPlan:
    """
    Deterministically build a bounded, deduplicated Brave query plan
    from DiscoveryStrategyProfile and DiscoveryScope parameters.
    Zero network or paid API calls.
    """
    budget = max(1, min(int(max_queries), 20))
    eff_markets = [m.strip() for m in markets if m and m.strip()] or ["Italy"]
    explicit_langs = [l.strip().lower() for l in (languages or []) if l and l.strip()]

    # Hard exclusions come strictly from explicit scope.excluded_keywords (never stripping '-software' from phrases)
    hard_neg_terms: List[str] = []
    for raw_neg in (excluded_keywords or []):
        cleaned = (raw_neg or "").strip().lstrip("-")
        if not cleaned:
            continue
        term = f'-"{cleaned}"' if " " in cleaned else f"-{cleaned}"
        if term.lower() not in [t.lower() for t in hard_neg_terms]:
            hard_neg_terms.append(term)
        if len(hard_neg_terms) >= 3:
            break

    # Round-robin across the 5 intent groups and across markets/languages for balanced diversity
    candidates: List[PlannedStrategyQuery] = []
    seen_sigs: List[Set[str]] = []
    dedup_skipped = 0

    # Build per-intent-group buckets ordered so each market's native language is tried first
    intent_buckets: Dict[str, List[Tuple[int, str, str, str, str, str]]] = {
        ig: [] for ig in QUERY_INTENT_GROUPS
    }
    market_lang_pairs: List[Tuple[str, Dict[str, Any], str]] = []
    for market in eff_markets:
        reg = get_regional_settings(market)
        native_lang = reg["search_lang"]
        if explicit_langs:
            ordered_langs = ([native_lang] if native_lang in explicit_langs else []) + [
                l for l in explicit_langs if l != native_lang
            ]
        else:
            ordered_langs = [native_lang]
        for lang in ordered_langs:
            market_lang_pairs.append((market, reg, lang))

    # Interleave market_lang_pairs by language-round so all markets get represented before repeating a market
    _MARKET_NATIVE_LANG_HINTS = {
        "netherlands": "nl",
        "nederland": "nl",
        "belgium": "nl",
        "austria": "de",
        "switzerland": "de",
    }
    max_langs_per_market = max((len(explicit_langs) if explicit_langs else 1), 1)
    ordered_pairs: List[Tuple[str, Dict[str, Any], str]] = []
    for l_idx in range(max_langs_per_market):
        for m_idx, market in enumerate(eff_markets):
            reg = get_regional_settings(market)
            native_lang = _MARKET_NATIVE_LANG_HINTS.get(market.strip().lower(), reg["search_lang"])
            if explicit_langs:
                m_langs = ([native_lang] if native_lang in explicit_langs else []) + [
                    l for l in explicit_langs if l != native_lang
                ]
            else:
                m_langs = [native_lang]
            if l_idx < len(m_langs):
                ordered_pairs.append((market, reg, m_langs[l_idx]))

    n_mkts = len(eff_markets)
    native_pairs = ordered_pairs[:n_mkts]
    extra_pairs = ordered_pairs[n_mkts:]
    for idx_g, intent_group in enumerate(QUERY_INTENT_GROUPS):
        rotated_pairs = (
            (native_pairs[idx_g % n_mkts:] + native_pairs[:idx_g % n_mkts]) + extra_pairs
            if native_pairs
            else ordered_pairs
        )
        max_phrases = max(
            len((_MULTILINGUAL_TEMPLATES.get(lang, _MULTILINGUAL_TEMPLATES["en"])).get(intent_group, []))
            for _, _, lang in rotated_pairs
        ) if rotated_pairs else 0
        for idx_p in range(max_phrases):
            for market, reg, lang in rotated_pairs:
                templates = _MULTILINGUAL_TEMPLATES.get(lang, _MULTILINGUAL_TEMPLATES["en"])
                phrases = templates.get(intent_group, [])
                if idx_p >= len(phrases):
                    continue
                phrase = phrases[idx_p]
                lang_negs = _LANGUAGE_NEGATIVE_TERMS.get(lang, _LANGUAGE_NEGATIVE_TERMS["en"])[:2] if include_optional_negatives else []
                eff_negs = list(hard_neg_terms)
                if intent_group != "digital_engineering_automation":
                    for ln in lang_negs:
                        if ln.lower() not in [t.lower() for t in eff_negs]:
                            eff_negs.append(ln)
                neg_suffix = " ".join(eff_negs)
                geo_tok = market if market.lower() not in phrase.lower() else ""
                kw_tok = " ".join(company_name_keywords[:2]) if company_name_keywords and idx_p == 0 else ""
                core = " ".join(part for part in (phrase, kw_tok, geo_tok) if part).strip()
                full_q = f"{core} {neg_suffix}".strip() if neg_suffix else core
                priority = 100 - (idx_p * 10) - idx_g
                intent_buckets[intent_group].append((priority, intent_group, market, reg["country"], lang, full_q))

    # True round-robin across all 5 intent groups until budget is reached
    raw_pool: List[Tuple[int, str, str, str, str, str]] = []
    bucket_iters = {ig: iter(intent_buckets[ig]) for ig in QUERY_INTENT_GROUPS}
    while bucket_iters:
        exhausted: List[str] = []
        for ig in QUERY_INTENT_GROUPS:
            it = bucket_iters.get(ig)
            if it is None:
                continue
            nxt = next(it, None)
            if nxt is None:
                exhausted.append(ig)
            else:
                raw_pool.append(nxt)
        for ig in exhausted:
            bucket_iters.pop(ig, None)

    for priority, intent_group, market, country_code, lang, full_q in raw_pool:
        if len(candidates) >= budget:
            break
        sig = _token_signature(full_q)
        if _is_near_duplicate(sig, seen_sigs):
            dedup_skipped += 1
            continue
        seen_sigs.append(sig)
        # Actual runtime multilingual vocabulary concept extraction for query transparency
        pos_concepts, _, _ = match_concepts(body_text=full_q, language_hint=lang)
        matched_cids = list(dict.fromkeys(m.concept_id for m in pos_concepts))[:6]
        t_ind = (
            strategy.target_industries[len(candidates) % len(strategy.target_industries)]
            if strategy.target_industries
            else ""
        )
        q_negs = [tok for tok in full_q.split() if tok.startswith("-")]
        candidates.append(
            PlannedStrategyQuery(
                query=full_q,
                intent_group=intent_group,
                market=market,
                country_code=country_code,
                language=lang,
                strategy_id=strategy.strategy_id,
                strategy_version=strategy.version,
                priority=priority,
                canonical_concepts=matched_cids,
                target_industry=t_ind,
                negative_terms=q_negs,
            )
        )

    kb_prov = None
    if isinstance(knowledge_context, dict):
        kb_prov = knowledge_context.get("provenance") or knowledge_context.get("frozen_ref")

    fp_material = json.dumps(
        {
            "strategy_id": strategy.strategy_id,
            "strategy_version": strategy.version,
            "weights": strategy.weights,
            "markets": eff_markets,
            "languages": explicit_langs,
            "excluded": hard_neg_terms,
            "budget": budget,
            "kb_snapshot": kb_prov.get("snapshot_id") if isinstance(kb_prov, dict) else None,
            "vocab_checksum": VOCABULARY_CHECKSUM,
        },
        sort_keys=True,
    )
    preview_fp = hashlib.sha256(fp_material.encode("utf-8")).hexdigest()[:16]

    return StrategyQueryPlan(
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        scope_id=scope_id,
        max_queries_budget=budget,
        dry_run=dry_run,
        queries=candidates,
        deduplicated_count=dedup_skipped,
        knowledge_provenance=kb_prov,
        vocabulary_version=VOCABULARY_VERSION,
        vocabulary_checksum=VOCABULARY_CHECKSUM,
        preview_fingerprint=preview_fp,
    )
