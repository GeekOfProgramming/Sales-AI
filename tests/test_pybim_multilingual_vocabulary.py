"""
tests/test_pybim_multilingual_vocabulary.py
Focused offline QA for PHASE-02L (Multilingual Engineering Vocabulary & Semantic Concept Foundation):
- Stable concept IDs, 5-language equivalence (it/en/de/fr/nl) + regional aliases
- Mixed-language & unknown-language handling (no TLD/country assumptions)
- Unicode, accents, apostrophes, hyphens, German compounds, multi-word phrases
- Safe word boundaries, negation, ambiguity, title/URL-only vs body evidence
- Real benchmark fixtures (Lylian Ollivier, Tecnoengineering, Studio Alzati, Ge-Group)
- pyBIM Knowledge mapping with commercial approval safety (ready/conditional/catalogued/withdrawn)
- Zero paid calls & legacy consumer compatibility
"""
from __future__ import annotations

from pathlib import Path

from sales_engine.knowledge import (
    CANONICAL_CONCEPTS,
    VOCABULARY_CHECKSUM,
    VOCABULARY_VERSION,
    KnowledgeContextCoordinator,
    PybimKnowledgeStore,
    VocabularyConsumerAdapter,
    analyze_text_with_vocabulary,
    import_pybim_knowledge,
    map_concepts_to_pybim_services,
    match_concepts,
)
from sales_engine.knowledge.vocabulary import (
    CONCEPTS_BY_ID,
    SUPPORTED_VOCABULARY_LANGUAGES,
    normalize_for_matching,
    normalize_language_code,
)

def _resolve_knowledge_input_dir() -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    for candidate in (
        repo_root.parent / "Knowledge-Input",
        Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input"),
    ):
        if candidate.is_dir():
            return candidate
    return repo_root.parent / "Knowledge-Input"


KNOWLEDGE_INPUT_DIR = _resolve_knowledge_input_dir()
CATALOG_JSON = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_MD = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def test_01_stable_concept_registry_and_five_language_equivalence():
    assert len(CANONICAL_CONCEPTS) == 55
    assert len(CONCEPTS_BY_ID) == 55
    assert VOCABULARY_VERSION == "1.0.0"
    assert len(VOCABULARY_CHECKSUM) == 64

    for c in CANONICAL_CONCEPTS:
        for lang in SUPPORTED_VOCABULARY_LANGUAGES:
            assert lang in c.terms_by_lang and len(c.terms_by_lang[lang]) >= 1

    # Regional aliases normalize cleanly without separate company identities
    assert normalize_language_code("de-AT") == "de"
    assert normalize_language_code("de-CH") == "de"
    assert normalize_language_code("fr-CH") == "fr"
    assert normalize_language_code("nl-BE") == "nl"

    # Five-language equivalence for MEP / Building Services
    samples = {
        "it": "Progettazione impianti MEP e impiantistica",
        "en": "Building services and MEP engineering",
        "de": "Technische Gebäudeausrüstung und Gebäudetechnik",
        "fr": "Bureau d'études fluides et synthèse technique",
        "nl": "Installatietechniek en gebouwgebonden installaties",
    }
    for lang, txt in samples.items():
        pos, _, langs = match_concepts(body_text=txt)
        cids = {m.concept_id for m in pos}
        assert "disc.mep_building_services" in cids, f"Failed for {lang}: {cids}"
        assert lang in langs


def test_02_unicode_accents_compounds_word_boundaries_negation_and_ambiguity():
    # Unicode & accents & apostrophes & mixed-language
    res_mixed = analyze_text_with_vocabulary(
        body_text="L'impresa offre Tragwerksplanung, Punktwolken e coordinamento BIM in Revit."
    )
    cids = {m.concept_id for m in res_mixed.matches}
    assert "disc.structural" in cids
    assert "bim.point_clouds" in cids
    assert "bim.coordination" in cids
    assert "bim.revit_parametric_families" in cids
    assert res_mixed.is_mixed_language is True
    assert res_mixed.has_meaningful_body_evidence is True

    # Safe word boundaries: 'academy' != 'cad', 'bimbo' != 'bim', 'revitalize' != 'revit'
    res_fp = analyze_text_with_vocabulary(
        body_text="Our academy helps revitalize community programs for every bimbo."
    )
    assert len(res_fp.matches) == 0

    # Negation handling across languages
    for neg_txt in (
        "Senza BIM e senza Revit",
        "Without BIM coordination",
        "Ohne BIM Modellierung",
        "Sans maquette numérique BIM",
        "Zonder BIM modellering",
    ):
        pos, neg, _ = match_concepts(body_text=neg_txt)
        assert len(neg) >= 1, f"Expected negation for: {neg_txt}"
        assert not any(m.category == "bim_digital_capability" for m in pos)

    # Ambiguous term ('agence' / 'studio' without engineering/BIM context)
    res_ambig = analyze_text_with_vocabulary(body_text="Agence creative communication et marketing.")
    for m in res_ambig.matches:
        if m.concept_id == "org.architecture_practice":
            assert m.ambiguous is True
            assert m.evidence_strength == "weak"

    # Unknown language handling (never assumes language from TLD/country)
    res_unk = analyze_text_with_vocabulary(
        body_text="Biuro projektowe konstrukcje stalowe.",
        url="https://example.pl/o-nas",
    )
    assert res_unk.detected_languages == ["unknown"]


def test_03_benchmark_fixtures_loarchi_tecno_alzati_gegroup():
    # 1. LYLIAN OLLIVIER (French slugs & concepts)
    res_loarchi = analyze_text_with_vocabulary(
        url="https://loarchi.com/agence/bureaux-tertiaire/batiment-industriel-agricole/renovation-maison-granville",
        body_text="Agence d'architecture: logement, bureaux tertiaire, bâtiment industriel et rénovation.",
    )
    lo_cids = {m.concept_id for m in res_loarchi.matches}
    assert "org.architecture_practice" in lo_cids
    assert "disc.architecture" in lo_cids
    assert "disc.energy_industrial" in lo_cids
    assert "disc.surveying_existing_buildings" in lo_cids
    assert "fr" in res_loarchi.detected_languages

    # 2. TECNOENGINEERING (multi-label + clienti vs privacy-policy distinction)
    res_tecno_bim = analyze_text_with_vocabulary(
        url="https://tecnoengineering.com/impianti-meccanici-bim/",
        body_text="Impianti meccanici BIM, impianti elettrici e speciali BIM in Revit. Prestazioni tecniche e professionali.",
    )
    t_cids = {m.concept_id for m in res_tecno_bim.matches}
    assert "disc.mechanical" in t_cids
    assert "disc.electrical" in t_cids
    assert "bim.revit_parametric_families" in t_cids
    assert "page.services" in t_cids

    res_clients = analyze_text_with_vocabulary(url="https://tecnoengineering.com/clienti/", body_text="I nostri clienti e committenti.")
    res_priv = analyze_text_with_vocabulary(url="https://tecnoengineering.com/privacy-policy/", body_text="Informativa privacy e cookie policy.")
    assert "PROJECTS" in res_clients.page_categories
    assert "LEGAL" not in res_clients.page_categories
    assert "LEGAL" in res_priv.page_categories

    # 3. STUDIO ALZATI (title-only extraction must be flagged as insufficient body evidence)
    res_alzati = analyze_text_with_vocabulary(
        url="https://studioalzati.it/progettazione-impianti/settore-energetico/settore-terziario",
        title="Studio Termotecnico Alzati - studioalzati",
        body_text="Studio Termotecnico Alzati - studioalzati",
    )
    assert res_alzati.is_title_or_url_only_evidence is True
    assert res_alzati.has_meaningful_body_evidence is False
    assert any(m.source_field == "url_slug" for m in res_alzati.matches)

    # 4. GE-GROUP (explicit BIM & discipline evidence)
    res_ge = analyze_text_with_vocabulary(
        url="https://ge-group.it/soluzioni/impianti/bim-mep/",
        body_text="Soluzioni BIM MEP, progettazione meccanica e progettazione elettrica.",
    )
    ge_cids = {m.concept_id for m in res_ge.matches}
    assert "disc.mep_building_services" in ge_cids
    assert "disc.mechanical" in ge_cids
    assert "disc.electrical" in ge_cids


def test_04_pybim_service_mapping_respects_commercial_approval_and_withdrawals(tmp_path: Path):
    store = PybimKnowledgeStore(db_path=str(tmp_path / "kb.sqlite3"))
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=store,
        activate_initial=True,
        actor="owner",
    )
    coord = KnowledgeContextCoordinator(store)
    session = coord.start_batch_context()

    # Withdraw S1-01 in a new revision
    v2 = session.snapshot.model_copy(
        update={
            "snapshot_id": "pybim_kb_v2_vocab",
            "parent_snapshot_id": session.snapshot.snapshot_id,
            "lifecycle_state": "proposed",
            "snapshot_checksum": "b" * 64,
            "services": [s for s in session.snapshot.services if s.service_id != "S1-01"],
        }
    )
    store.save_snapshot(v2, activate_if_first=False)
    rev2 = store.record_approval_revision(
        "pybim_kb_v2_vocab",
        actor="owner",
        reason="Withdraw S1-01",
        base_revision=session.frozen_ref.approval_revision,
    )
    store.activate_version("pybim_kb_v2_vocab", actor="owner", reason="Promote v2", approval_revision=rev2.approval_revision)

    resumed = coord.resume_with_frozen_ref(session.frozen_ref)
    res = analyze_text_with_vocabulary(
        body_text="Studio di architettura con modellazione BIM Revit, Dynamo e automazione Revit API.",
        knowledge_session=resumed,
    )
    by_sid = {s.service_id: s for s in res.mapped_services}
    assert "S1-01" in by_sid
    assert by_sid["S1-01"].commercial_state == "withdrawn"
    assert by_sid["S1-01"].is_unconditional_offer is False

    # Any conditional/catalogued service mapped from the catalog is never an unconditional offer
    cond_ids = {s.service_id for s in session.snapshot.services if s.commercial_status in ("user_confirmed_conditional", "catalogued_phase1")}
    for sid, mapped in by_sid.items():
        if sid in cond_ids:
            assert mapped.is_unconditional_offer is False

    adapter = VocabularyConsumerAdapter(knowledge_session=resumed)
    readiness = adapter.get_consumer_readiness()
    assert readiness["crawler_url_prioritization"]["prepared_contract"] is True
    assert readiness["crawler_url_prioritization"]["runtime_integrated"] is False
    terms = adapter.get_multilingual_terms_for_category("engineering_discipline")
    assert len(terms["nl"]) >= 10
