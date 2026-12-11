# PHASE-02A-06 — Deterministic Discovery Strategy Benchmark Report

- **Dataset Version:** `1.0.0` (`sales_engine/discovery_v2/strategy_benchmark.py`)
- **Total Fixtures:** `24` (`20` synthetic, `3` documented-observation-inspired, `1` mixed)
- **Languages Covered:** `IT`, `EN`, `DE`, `FR`, `NL` (including `de-AT` and `de-CH`/`fr-CH` mixed) + `unknown`
- **Knowledge & Vocabulary Baseline:** `62` services / `6` families / `3` packages (`34` ready / `18` catalogued / `10` conditional), Vocabulary `v1.0.0` (`55` concepts, `d118122b7f75`), Strategy `pyBIM Strategic Discovery V1` (`40/30/20/5/5/0` weights)
- **Important Disclaimer:** All precision/recall/query-efficiency figures below are measured on deterministic local fixtures and mocked search inputs — **not** real Brave Search engine precision/recall or production lead-conversion quality.

---

## 1. Expected Classification Methodology

Expected relevance labels (`expected_relevant` in `FROZEN_BENCHMARK_FIXTURES`) were frozen **before** executing the scorer:
- **Binary Labelled Cohort (`16` positive, `4` negative):** Positive relevance threshold = `strategic_fit_score >= 40` (`medium_fit` / `high_fit` / `excellent_fit`), `not is_insufficient_evidence`, and `not is_excluded_or_suppressed`.
- **N/A Cohort (`4` fixtures excluded from binary P/R):**
  - `bm_12_manufacturer_supplier_nl` (supplier/manufacturer relationship ambiguity)
  - `bm_16_ambiguous_relationship_fr` (partner/competitor/training overlap)
  - `bm_17_evidence_poor_it` (Studio Alzati empty/title-only evidence gap — must stay `Insufficient Evidence`, not `Low observed relevance`)
  - `bm_21_excluded_suppressed_it` (DNC/excluded candidate — score `80` in isolation, but runtime exclusion blocks outreach)

---

## 2. Actual Measured Metrics (Un-Tuned Scorer)

| Metric | Measured Value |
|---|---:|
| Binary Labelled Fixtures | `20` (`TP=16`, `FP=0`, `TN=4`, `FN=0`) |
| N/A Cohort | `4` |
| **Precision** | `1.0000` (`16 / 16`) |
| **Recall** | `1.0000` (`16 / 16`) |
| **False Positives / False Negatives** | `0` / `0` |
| **Multilingual Equivalence (`EN` / `DE` / `NL` MEP)** | `90` / `82` / `82` (`8`-point spread) |
| **Deduplication Score Delta (`bm_18`)** | `0` (`71` single vs `71` duplicated) |

### Selected Ranking Examples
- `bm_01_bim_specialized_it` (`it`, synthetic): `90` (`excellent_fit`, 11 concepts)
- `bm_22_equiv_mep_en` (`en`, synthetic): `90` (`excellent_fit`, 8 concepts)
- `bm_23_equiv_mep_de` / `bm_24_equiv_mep_nl` (`de`/`nl`, synthetic): `82` (`excellent_fit`, 8–9 concepts)
- `bm_06_contractor_epc_en` (`en`, synthetic): `76` (`high_fit`, 9 concepts)
- `bm_10_hybrid_eng_software_de` (`de`, synthetic): `70` (`high_fit`, 8 concepts — preserved, not suppressed)
- `bm_13_relevant_no_bim_it` (`it`, synthetic): `55` (`medium_fit`, 10 concepts)
- `bm_03_multidisciplinary_de` (`de`, synthetic): `46` (`medium_fit`, 10 concepts)
- `bm_17_evidence_poor_it` (`it`, documented-inspired): `0` (`Insufficient Evidence`)

---

## 3. Query Planning Efficiency (5-Language Dry Run)

- **Queries Generated:** `20 / 20` (respects max budget `20`); `9` near-duplicate queries eliminated.
- **Languages Covered:** `['de', 'en', 'fr', 'it', 'nl']` (all 5 languages represented).
- **Unconditional `-software` Exclusion:** `False` (hybrid engineering/software firms remain discoverable).
- **Deterministic Parity:** Identical `preview_fingerprint` (`f801558a84fef221`) between Dry Run preview and execution planner.

---

## 4. Quality Limitations & Runtime Findings (Observed Without Tuning)

1. **Multi-Market Intent Starvation:** With `5` markets x `5` languages and `max_queries=20`, `build_strategy_query_plan` filled all `20` slots from `potential_engineering_customers` and `technical_bim_partners` before reaching `project_engineering_demand`, `digital_engineering_automation`, or `bim_recruitment_signals`.
2. **Legacy Scorer Keyword Bias:** `bm_03_multidisciplinary_de` scored `46` (vs `90` for `bm_01_bim_specialized_it`) and `EN=90` vs `DE/NL=82` because `score_candidate_strategically` still computes points from IT/EN-heavy `DEFAULT_SPECIALIZATION_SIGNALS` while vocabulary concepts enrich provenance without altering points.
3. **`Insufficient Evidence` vs Negative-Evidence Tagging:** `bm_11_software_only_en` and `bm_15_negated_bim_de` scored `0` and received `"Insufficient observed evidence"` in `selection_reasons` even though they had negative/negated evidence rather than missing evidence.
4. **Runtime Callers:** `router.py` Dry Run preview and `score_candidate_strategically` use the shared planner/vocabulary with frozen `KnowledgeContextCoordinator` provenance, zero per-company KB fetches, and zero automatic qualification or exclusion overrides.

---

## 5. Prepared `PHASE-02B-01` Implementation Sequence (Not Yet Implemented)

1. **Extraction Quality Contract:** Separate HTTP `FETCH_SUCCESS` from content extraction quality (`EMPTY_BODY`, `TITLE_ONLY`, `BOILERPLATE_ONLY`, `EXTRACTION_OK`); address **Studio Alzati** title-only extraction (`cleaned_text == <title>`).
2. **Safe Content Deduplication:** Never discard distinct URLs when extraction failed or returned title-only text; preserve unique page evidence.
3. **Continue Crawl & Frontier Reliability:** Diagnose and fix **Tecnoengineering** `WebsiteCrawlerV2.crawl_website(..., resume_snapshot_id=...)` unhandled exception (`diag_17e70dd4c6`), durable frontier persistence, and retry of eligible failed URLs while preserving prior snapshots.
4. **Verified Domain Migration (`B-HIVE`):** Implement explicit verified canonical domain migration (`b-hive.fr` -> `b-hive.group`) preserving candidate identity, aliases, history, and SSRF/robots safeguards.
5. **Bounded Rendering Fallback & Crawler Relevance:** Design bounded JS-rendering fallback for SPA/title-only sites and wire `CrawlerKnowledgeContext` + `VocabularyConsumerAdapter` (`runtime_integrated=True` once wired).
