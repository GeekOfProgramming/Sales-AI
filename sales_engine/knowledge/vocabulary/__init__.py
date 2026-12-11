"""Multilingual Engineering Vocabulary & Semantic Concept Foundation (PHASE-02L)."""

from sales_engine.knowledge.vocabulary.matcher import (
    VocabularyConsumerAdapter,
    analyze_text_with_vocabulary,
    fold_accents,
    map_concepts_to_pybim_services,
    match_concepts,
    normalize_for_matching,
    normalize_language_code,
    normalize_url_slug,
)
from sales_engine.knowledge.vocabulary.models import (
    REGIONAL_LANGUAGE_ALIASES,
    SUPPORTED_VOCABULARY_LANGUAGES,
    VOCABULARY_VERSION,
    CanonicalConcept,
    ConceptCategory,
    ConceptMatchResult,
    EvidenceStrength,
    MappedServiceRelevance,
    MatchType,
    SourceFieldType,
    VocabularyAnalysisResult,
)
from sales_engine.knowledge.vocabulary.registry import (
    CANONICAL_CONCEPTS,
    CONCEPTS_BY_ID,
    VOCABULARY_CHECKSUM,
)

__all__ = [
    "CANONICAL_CONCEPTS",
    "CONCEPTS_BY_ID",
    "REGIONAL_LANGUAGE_ALIASES",
    "SUPPORTED_VOCABULARY_LANGUAGES",
    "VOCABULARY_CHECKSUM",
    "VOCABULARY_VERSION",
    "CanonicalConcept",
    "ConceptCategory",
    "ConceptMatchResult",
    "EvidenceStrength",
    "MappedServiceRelevance",
    "MatchType",
    "SourceFieldType",
    "VocabularyAnalysisResult",
    "VocabularyConsumerAdapter",
    "analyze_text_with_vocabulary",
    "fold_accents",
    "map_concepts_to_pybim_services",
    "match_concepts",
    "normalize_for_matching",
    "normalize_language_code",
    "normalize_url_slug",
]
