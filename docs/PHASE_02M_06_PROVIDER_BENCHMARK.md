# `PHASE-02M-06` Six-Provider Quality, Reliability & Cost Benchmark

## 1. Benchmark Foundation (`PHASE-02M-06A` — Completed, Mock-Verified Only)

- **Module:** [provider_benchmark.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/provider_benchmark.py) (`BENCHMARK_FIXTURE_VERSION = 2026-12-14.02m06a.v1`).
- **Frozen Synthetic Fixtures (`8` cases across `IT / EN / DE / FR / NL`):**
  1. `fx_arch_it` — Architecture practice (IT)
  2. `fx_mep_de` — MEP engineering consultancy (DE)
  3. `fx_bim_nl` — BIM specialist (NL)
  4. `fx_multi_fr` — Multidisciplinary engineering firm (FR)
  5. `fx_contractor_en` — Contractor (EN)
  6. `fx_hybrid_it` — Hybrid engineering/software firm (IT)
  7. `fx_incomplete_en` — Incomplete website evidence (EN)
  8. `fx_contradictory_de` — Contradictory company information (DE, flagged for operator review)
- **Configurable Scoring Weights:**
  - Factual correctness: `25%`
  - Evidence grounding: `25%`
  - 13-field coverage: `15%`
  - Multilingual quality: `10%`
  - Reliability & JSON validity: `10%`
  - Paid-equivalent cost: `10%`
  - Latency: `5%`
- **Scoring Invariants:** Correctly reporting `"Not found"` for missing evidence is **never** penalized; fabricated missing fields, unsupported claims, incorrect contact info, and false citations are explicitly penalized. No paid AI judge is used. Mocked runs validate harness mechanics only and **never publish a real provider ranking** (`ranking_published = False`).

## 2. Six-Provider Readiness & Live Execution Matrix (`PHASE-02M-06B` Prep)

All six providers (`gemini`, `groq`, `openai`, `openrouter`, `cohere`, `nvidia`) are `IMPLEMENTED` and `MOCK_VERIFIED` via `six_provider_registry.py` and `pricing_config.py`:
- **Google Gemini** (`gemini-3.5-flash-lite`, `gemini-2.5-flash-lite`): `OPERATIONAL_BASELINE`, priced, `LIVE_VERIFICATION_PENDING`.
- **OpenAI** (`gpt-4o-mini` priced; `gpt-4.1-mini` output pricing `UNKNOWN`): `OWNER_VERIFICATION_REQUIRED`, `LIVE_VERIFICATION_PENDING`.
- **GroqCloud** (`llama-3.3-70b-versatile`): pricing `UNKNOWN`, `OWNER_VERIFICATION_REQUIRED`, `LIVE_VERIFICATION_PENDING`.
- **OpenRouter** (`openai/gpt-4o-mini` priced, `allow_fallbacks=false`, `data_collection=deny`): `OWNER_VERIFICATION_REQUIRED`, `LIVE_VERIFICATION_PENDING`.
- **Cohere** (`command-r-08-2024`): `TRIAL_OR_NONCOMMERCIAL_ONLY`, `COMMERCIAL_ACTIVATION_BLOCKED`.
- **NVIDIA NIM** (hosted non-commercial): pricing/schema `UNKNOWN`, `COMMERCIAL_ACTIVATION_BLOCKED`.

**Proposed `PHASE-02M-06B` Live Bounds (Unauthorized until separate owner approval):**
- Max `8` requests per model (`fx_arch_it` .. `fx_contradictory_de`), `max_output_tokens = 1200`, zero automatic fallback, and explicit per-model financial caps computed via `pricing_config.py` (models with `UNKNOWN` pricing remain blocked until verified).
