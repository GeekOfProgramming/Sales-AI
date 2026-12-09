import pytest

from sales_engine.candidates.classifier import CompanyClassifier
from sales_engine.candidates.models import CandidateCompany, DiscoveryObservation
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import (
    DEFAULT_STRATEGY_WEIGHTS,
    DiscoveryStrategyProfile,
)


def _default_strategy() -> DiscoveryStrategyProfile:
    return DiscoveryStrategyProfile()


def test_01_mep_arch_structural_contractor_and_bim_provider_fixtures():
    strat = _default_strategy()

    # 1. MEP engineering with BIM/Revit + hiring/project capacity
    mep = score_candidate_strategically(
        candidate_id="cand:mep",
        company_name="Studio Termotecnico Rossi S.r.l.",
        domain="rossimpianti.it",
        observations=[
            StrategicObservation(
                url="https://rossimpianti.it/contatti",
                title="Studio Termotecnico Rossi — Progettazione Impianti MEP & Revit MEP",
                snippet="Progettazione impianti HVAC, Revit MEP, coordinamento BIM, ISO 19650, ricerca BIM Coordinator, grandi opere.",
                domain="rossimpianti.it",
                country="Italy",
                contact_emails=["info@rossimpianti.it"],
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert mep.strategic_fit_score >= 85
    assert mep.fit_band == "excellent_fit"
    assert mep.industry_classification == "MEP Engineering"
    assert "potential_customer" in mep.relationship_hypotheses
    assert mep.dimension_points["geographic_relevance"] == 0
    assert sum(mep.dimension_points.values()) == mep.strategic_fit_score

    # 2. Architecture practice
    arch = score_candidate_strategically(
        candidate_id="cand:arch",
        company_name="Studio di Architettura Bianchi",
        domain="bianchiarch.it",
        observations=[
            StrategicObservation(
                url="https://bianchiarch.it/",
                title="Studio di Architettura Bianchi — Progettazione Architettonica BIM",
                snippet="Modellazione BIM con Autodesk Revit e IFC openBIM per progetti residenziali e commerciali.",
                domain="bianchiarch.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert arch.industry_classification == "Architecture"
    assert "potential_customer" in arch.relationship_hypotheses
    assert arch.strategic_fit_score >= 65

    # 3. Structural engineering firm
    struct = score_candidate_strategically(
        candidate_id="cand:struct",
        company_name="Ingegneria Strutture Verdi",
        domain="verdistruct.it",
        observations=[
            StrategicObservation(
                url="https://verdistruct.it/",
                title="Progettazione Strutturale e Ingegneria Strutture BIM",
                snippet="Calcolo sismico, Revit, IFC, clash detection e progetti infrastrutturali.",
                domain="verdistruct.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert struct.industry_classification == "Structural Engineering"
    assert "potential_customer" in struct.relationship_hypotheses

    # 4. General contractor
    gc = score_candidate_strategically(
        candidate_id="cand:gc",
        company_name="Costruzioni Alfa S.p.A.",
        domain="alfacostruzioni.it",
        observations=[
            StrategicObservation(
                url="https://alfacostruzioni.it/",
                title="Impresa di Costruzioni Alfa — General Contractor",
                snippet="Appalti pubblici e cantiere digitale, coordinamento BIM e subappalto modellazione BIM.",
                domain="alfacostruzioni.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert gc.industry_classification == "General Contractors"
    assert "potential_customer" in gc.relationship_hypotheses

    # 5. BIM technical service provider: non-exclusive customer + partner + competitor
    bim_prov = score_candidate_strategically(
        candidate_id="cand:bim_prov",
        company_name="DigitalBIM Engineering S.r.l.",
        domain="digitalbim.it",
        observations=[
            StrategicObservation(
                url="https://digitalbim.it/",
                title="DigitalBIM — Modellazione BIM, Revit API & Dynamo Automation",
                snippet="Servizi di BIM coordination, pyRevit, overflow support e automazione digitale.",
                domain="digitalbim.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert bim_prov.industry_classification == "BIM Engineering"
    assert set(bim_prov.relationship_hypotheses) >= {"potential_customer", "technical_partner", "potential_competitor"}
    assert bim_prov.strategic_fit_score >= 65


def test_02_reseller_directory_and_unrelated_filtered_properly():
    strat = _default_strategy()

    reseller = score_candidate_strategically(
        candidate_id="cand:reseller",
        company_name="CAD Store Italia",
        domain="cadstore.it",
        observations=[
            StrategicObservation(
                url="https://cadstore.it/revit",
                title="CAD Store — Rivenditore Autodesk Gold Partner",
                snippet="Vendita licenze Autodesk Revit, software reseller e corsi BIM.",
                domain="cadstore.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert reseller.entity_type == "reseller"
    assert reseller.relationship_hypotheses == ["unrelated"]
    assert reseller.strategic_fit_score == 0

    directory = score_candidate_strategically(
        candidate_id="cand:dir",
        company_name="PagineGialle",
        domain="paginegialle.it",
        observations=[
            StrategicObservation(
                url="https://www.paginegialle.it/ricerca/bim",
                title="Elenco aziende BIM in Italia",
                snippet="Trova aziende di progettazione impianti BIM e Revit.",
                domain="paginegialle.it",
            )
        ],
        strategy=strat,
    )
    assert directory.entity_type == "directory"
    assert directory.relationship_hypotheses == ["unrelated"]
    assert directory.strategic_fit_score == 0

    unrelated = score_candidate_strategically(
        candidate_id="cand:bakery",
        company_name="Panificio Artigianale",
        domain="panificiorossi.it",
        observations=[
            StrategicObservation(
                url="https://panificiorossi.it/",
                title="Panificio Artigianale Rossi",
                snippet="Pane fresco, dolci tipici e pasticceria a Bolzano.",
                domain="panificiorossi.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert unrelated.industry_classification == "Unrelated"
    assert unrelated.relationship_hypotheses == ["unrelated"]
    assert unrelated.strategic_fit_score == 0


def test_03_negation_deduplication_multilingual_missing_and_zero_geography():
    strat = _default_strategy()

    # 1. Negated BIM should NOT award BIM points and must record contradictory_signals
    neg = score_candidate_strategically(
        candidate_id="cand:neg",
        company_name="Studio Impianti Tradizionale",
        domain="impiantitrad.it",
        observations=[
            StrategicObservation(
                url="https://impiantitrad.it/",
                title="Progettazione impianti HVAC",
                snippet="Lavoriamo senza BIM e non utilizziamo Revit per i nostri progetti.",
                domain="impiantitrad.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert neg.dimension_points["bim_revit_digital_signals"] == 0
    assert set(neg.contradictory_signals) >= {"bim", "revit"}

    # 2. Repeated single generic 'BIM' keyword must NOT inflate score or award full 40 BIM points
    rep = score_candidate_strategically(
        candidate_id="cand:rep",
        company_name="Studio Ripetuto",
        domain="studioripetuto.it",
        observations=[
            StrategicObservation(url="https://studioripetuto.it/1", title="BIM BIM BIM", snippet="BIM BIM BIM BIM", domain="studioripetuto.it"),
            StrategicObservation(url="https://studioripetuto.it/2", title="BIM", snippet="BIM BIM", domain="studioripetuto.it"),
        ],
        strategy=strat,
    )
    assert rep.dimension_points["bim_revit_digital_signals"] <= 10
    assert rep.weak_signals

    # 3. Missing evidence remains unknown (0 score, low confidence, not negative)
    empty = score_candidate_strategically(
        candidate_id="cand:empty",
        company_name="Mystery S.r.l.",
        domain="mystery.it",
        observations=[],
        strategy=strat,
    )
    assert empty.strategic_fit_score == 0
    assert empty.evidence_confidence == 0.0
    assert "Insufficient observed evidence" in empty.selection_reasons[0]

    # 4. Identical evidence in Italy vs Germany produces exact identical score (geographic weight = 0)
    obs_it = StrategicObservation(
        url="https://ing-demo.eu/",
        title="Tragwerksplanung & Revit BIM Automation",
        snippet="Progettazione strutturale, Revit API, Dynamo, openBIM IFC, portfolio.",
        domain="ing-demo.eu",
        country="Italy",
        is_official_site=True,
    )
    obs_de = StrategicObservation(
        url="https://ing-demo.eu/",
        title="Tragwerksplanung & Revit BIM Automation",
        snippet="Progettazione strutturale, Revit API, Dynamo, openBIM IFC, portfolio.",
        domain="ing-demo.eu",
        country="Germany",
        is_official_site=True,
    )
    s_it = score_candidate_strategically(candidate_id="c1", company_name="Ing Demo", domain="ing-demo.eu", observations=[obs_it], strategy=strat)
    s_de = score_candidate_strategically(candidate_id="c2", company_name="Ing Demo", domain="ing-demo.eu", observations=[obs_de], strategy=strat)
    assert s_it.strategic_fit_score == s_de.strategic_fit_score
    assert s_it.dimension_points == s_de.dimension_points


def test_04_custom_weights_and_legacy_classifier_compatibility():
    # Custom weights where geographic_relevance = 20 and bim_revit_digital_signals = 20
    custom = DiscoveryStrategyProfile(
        version=2,
        weights={
            "service_industry_relevance": 30,
            "bim_revit_digital_signals": 20,
            "commercial_opportunity": 20,
            "geographic_relevance": 20,
            "project_technical_capacity": 5,
            "business_contact_info": 5,
        },
    )
    res_custom = score_candidate_strategically(
        candidate_id="cand:cust",
        company_name="MEP Demo",
        domain="mepdemo.it",
        observations=[
            StrategicObservation(
                url="https://mepdemo.it/",
                title="Progettazione impianti HVAC Revit MEP",
                snippet="BIM coordination, IFC, Dynamo, ISO 19650, lavori.",
                domain="mepdemo.it",
                country="Italy",
                is_official_site=True,
            )
        ],
        strategy=custom,
        target_markets=["Italy"],
    )
    assert res_custom.strategy_version == 2
    assert res_custom.dimension_points["geographic_relevance"] == 20
    assert res_custom.dimension_points["bim_revit_digital_signals"] == 20
    assert sum(res_custom.dimension_points.values()) == res_custom.strategic_fit_score

    # Compare on identical fixture with legacy CompanyClassifier (unchanged behavior)
    legacy = CompanyClassifier()
    cand = CandidateCompany(
        candidate_id="cand:cust",
        company_name="MEP Demo",
        normalized_company_name="mep demo",
        company_domain="mepdemo.it",
        country="Italy",
    )
    obs = [
        DiscoveryObservation(
            observation_id="obs_1",
            source_name="brave_job_search",
            company_name="MEP Demo",
            company_domain="mepdemo.it",
            evidence_url="https://mepdemo.it/",
            raw_title="Progettazione impianti HVAC Revit MEP",
            raw_snippet="BIM coordination, IFC, Dynamo, ISO 19650.",
        )
    ]
    legacy_out = legacy.classify(cand, obs)
    assert legacy_out.candidate_id == "cand:cust"
    assert legacy_out.outcome is not None
    assert legacy_out.relationship_type is not None
