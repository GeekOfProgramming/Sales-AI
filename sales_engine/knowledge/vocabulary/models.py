from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

VOCABULARY_VERSION = "1.0.0"

SUPPORTED_VOCABULARY_LANGUAGES = ("it", "en", "de", "fr", "nl")

REGIONAL_LANGUAGE_ALIASES: Dict[str, str] = {
    "it-it": "it",
    "it-ch": "it",
    "en-gb": "en",
    "en-us": "en",
    "de-de": "de",
    "de-at": "de",
    "de-ch": "de",
    "fr-fr": "fr",
    "fr-ch": "fr",
    "fr-be": "fr",
    "nl-nl": "nl",
    "nl-be": "nl",
}

ConceptCategory = Literal[
    "company_organization",
    "engineering_discipline",
    "bim_digital_capability",
    "commercial_capacity",
    "page_purpose",
]

EvidenceStrength = Literal["strong", "moderate", "weak"]
SourceFieldType = Literal["body", "title", "url_slug", "heading", "meta", "unknown"]
MatchType = Literal[
    "exact_term",
    "synonym",
    "abbreviation",
    "multi_word_phrase",
    "compound_token",
    "url_slug_token",
]


class CanonicalConcept(BaseModel):
    concept_id: str
    category: ConceptCategory
    terms_by_lang: Dict[str, List[str]] = Field(default_factory=dict)
    synonyms_by_lang: Dict[str, List[str]] = Field(default_factory=dict)
    abbreviations: List[str] = Field(default_factory=list)
    multi_word_expressions: Dict[str, List[str]] = Field(default_factory=dict)
    positive_context: List[str] = Field(default_factory=list)
    negative_context: List[str] = Field(default_factory=list)
    ambiguous_terms: List[str] = Field(default_factory=list)
    relevant_service_ids: List[str] = Field(default_factory=list)
    default_evidence_strength: EvidenceStrength = "moderate"
    page_category: Optional[str] = None
    provenance: str = "pybim_phase_02l_v1"
    version: str = VOCABULARY_VERSION


class ConceptMatchResult(BaseModel):
    concept_id: str
    category: ConceptCategory
    matched_text: str
    source_field: SourceFieldType
    detected_language: str = "unknown"
    language_uncertain: bool = False
    match_type: MatchType
    evidence_strength: EvidenceStrength
    negated: bool = False
    ambiguous: bool = False
    is_title_or_url_only: bool = False
    relevant_service_ids: List[str] = Field(default_factory=list)
    page_category: Optional[str] = None
    vocabulary_version: str = VOCABULARY_VERSION


class MappedServiceRelevance(BaseModel):
    service_id: str
    technical_relevance: bool = True
    commercial_state: str
    approval_decision: str
    is_unconditional_offer: bool = False
    matched_concept_ids: List[str] = Field(default_factory=list)


class VocabularyAnalysisResult(BaseModel):
    vocabulary_version: str = VOCABULARY_VERSION
    vocabulary_checksum: str
    detected_languages: List[str] = Field(default_factory=list)
    is_mixed_language: bool = False
    has_meaningful_body_evidence: bool = False
    is_title_or_url_only_evidence: bool = False
    matches: List[ConceptMatchResult] = Field(default_factory=list)
    negated_matches: List[ConceptMatchResult] = Field(default_factory=list)
    page_categories: List[str] = Field(default_factory=list)
    mapped_services: List[MappedServiceRelevance] = Field(default_factory=list)
    knowledge_provenance: Optional[Dict[str, Any]] = None
