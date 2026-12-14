# `PHASE-02M` — Multi-Provider Inventory, Capability Audit & Roadmap

> **Document Status:** `PHASE-02M-01` Audit & Design Specification (Documentation Only — No Active Code, Schema, or Financial Policy Changes)  
> **Check Date:** `2026-12-11`  
> **Baseline:** `feature/sales-ai-intelligent-discovery-research` @ `7ca27372e2b0c5cf5186ae2e29f05723dd38af20` (Commit 69 operational ancestor `c16d75d8e71e405249260d89f1eb001f3048466b`)  
> **Owner Target Configuration (Future):** Default Provider = `Google Gemini`, Research Mode = `Missing Fields`, Company Cumulative Ceiling = `USD 0.15`, Search Engine = `Brave Search`, Discovery Assessment = `Hybrid`, Manual Operator Provider/Model Selection Only (**Zero Automatic Provider Fallback**).

---

## 1. Existing Six-Provider Inventory (`Mission 1`)

| # | Provider | Env Variable (DPAPI Vault) | Implementation Classification | Current Codebase State & Gaps |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **Google Gemini** | `GEMINI_API_KEY` | **Partially implemented** *(Runtime-verified for Research)* | Wired in `build_analysis_gateway` (`OpenAIProvider` -> `https://generativelanguage.googleapis.com/v1beta/openai`), `gemini_reliability.py`, `pricing_config.py`, `company_analysis_service.py`. Not yet wired into multi-provider UI selector or `model_catalog.py` default catalog. |
| 2 | **OpenAI** | `OPENAI_API_KEY` | **Partially implemented** *(Runtime verification pending)* | `OpenAIProvider` (`https://api.openai.com/v1`), `build_analysis_gateway` (`pid == "openai"`), `pricing_config.py` (`openai:gpt-4o-mini`), legacy aliases in `model_catalog.py`. Not exposed in Research Review UI or verified on 13-field extraction. |
| 3 | **Cohere** | `COHERE_API_KEY` | **Partially implemented** *(Runtime verification pending)* | Native `CohereProvider` (`https://api.cohere.com/v2/chat`), `output_schemas.py` (`to_cohere_json_schema`), `budget_ledger.py` (`VERIFIED_COHERE_TRIAL`). **Not** wired in `build_analysis_gateway`, `pricing_config.py`, `model_catalog.py`, or Research UI. |
| 4 | **GroqCloud** | `GROQ_API_KEY` | **Configured only** *(Runtime verification pending)* | `GROQ_API_KEY` in `OpenAIProvider.PROVIDER_ENV_VARS`; `api.groq.com` in `DEFAULT_ALLOWED_HOSTS`; vault entry in `scripts/SALESAI-SEVEN-PROVIDERS.ps1`. No `build_analysis_gateway` route (`base_url` defaults to OpenAI!), no pricing/catalog/UI. |
| 5 | **OpenRouter** | `OPENROUTER_API_KEY` | **Configured only** *(Runtime verification pending)* | `OPENROUTER_API_KEY` in `OpenAIProvider.PROVIDER_ENV_VARS`; `openrouter.ai` in `DEFAULT_ALLOWED_HOSTS`; vault entry in `scripts/SALESAI-SEVEN-PROVIDERS.ps1`. No `build_analysis_gateway` route, no `provider` routing/provenance guard, no pricing/UI. |
| 6 | **NVIDIA NIM** | `NVIDIA_API_KEY` | **Configured only** *(Runtime verification pending)* | `NVIDIA_API_KEY` in `OpenAIProvider.PROVIDER_ENV_VARS`; `integrate.api.nvidia.com` in `DEFAULT_ALLOWED_HOSTS`; vault entry in `scripts/SALESAI-SEVEN-PROVIDERS.ps1`. No `build_analysis_gateway` route, no commercial/license gate, no pricing/UI. |

> **Credential Rule:** DPAPI vault presence (`scripts/SALESAI-SEVEN-PROVIDERS.ps1`) does **not** prove an active, funded, or commercially licensed account. All 6 accounts require explicit owner entitlement verification before live execution.

### Exact Reusable Modules
- **Gateway Core:** `sales_engine/llm_gateway/` (`contracts.py`, `interface.py`, `registry.py`, `config.py`, `router.py`, `model_catalog.py`, `output_schemas.py`, `output_validation.py`, `errors.py`, `rate_limit_diagnostics.py`).
- **Adapters:** `sales_engine/llm_gateway/providers/openai_provider.py` (supports OpenAI-compatible HTTPS endpoints with strict host allowlist), `sales_engine/llm_gateway/providers/cohere_provider.py` (native Cohere v2 REST adapter).
- **Reliability & Financial Controls:** `sales_engine/llm_gateway/gemini_reliability.py`, `sales_engine/llm_gateway/budget_ledger.py`, `sales_engine/llm_gateway/runtime_guards.py`, `sales_engine/research/pricing_config.py`, `sales_engine/research/research_budget.py`.
- **Entry Points:** `sales_engine/research/company_analysis_service.py` (`build_analysis_gateway`, `estimate_analysis_preflight`, `execute_company_analysis`), `sales_engine/discovery/brave_search.py`, `sales_engine/discovery_v2/`, `scripts/SALESAI-SEVEN-PROVIDERS.ps1`.

---

## 2. Official Provider Capability & Pricing Audit (`Mission 2`)

*Checked `2026-12-11` from public official documentation only (zero authenticated API calls). Account-specific entitlements/quotas are marked `OWNER_VERIFICATION_REQUIRED`.*

| Provider & Model ID | Transport | Text / JSON / JSON Schema | Context / Max Out | Languages (Doc) | Input / Output Price (per 1M) | Availability & Account Limit | Tool / Search | Commercial & Data Retention Policy | Doc URL |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **google / `gemini-2.5-flash-lite`** | OpenAI-compat + Gemini REST | Text, JSON, Native JSON Schema | `1M` / `65,536` | Multilingual | `$0.10` / `$0.40` | Paid + AI Studio Free Tier; Account RPM/TPM/RPD: `OWNER_VERIFICATION_REQUIRED` | Function calling, Search grounding (native) | Paid tier: **no training** on prompts; 55-day Trust & Safety log. Free AI Studio tier may train. Commercial OK on Paid tier. | `https://ai.google.dev/gemini-api/docs/models` / `https://cloud.google.com/vertex-ai/pricing` |
| **google / `gemini-3.5-flash-lite`** | OpenAI-compat + Gemini REST | Text, JSON, Native JSON Schema | `1M` *(in catalog)* | Multilingual | `$0.30` / `$2.50` *(repo catalog)* | Paid Pay-as-you-go; Account RPM/TPM/RPD: `OWNER_VERIFICATION_REQUIRED` | Function calling | Same Google Gemini Paid API terms (no training on paid API; 55-day abuse log). | `https://cloud.google.com/vertex-ai/pricing` |
| **groq / `llama-3.3-70b-versatile`** *(or `gpt-oss-20b` / `llama-3.1-8b-instant`)* | OpenAI-compat (`https://api.groq.com/openai/v1`) | Text, JSON, `json_schema` (on supported models) | `128K`–`131K` | Multilingual (EN/EU) | Token-billed per model; `OWNER_VERIFICATION_REQUIRED` for exact current Groq SKU sheet | Free Plan (sample ~30 RPM / 1K RPD / 8K TPM / 200K TPD) & Developer Paid Plan; Account tier: `OWNER_VERIFICATION_REQUIRED` | Tool calling | **Default No-Retention** for inference; up to 30d troubleshooting/abuse log. Free-tier commercial terms: `OWNER_VERIFICATION_REQUIRED`. | `https://console.groq.com/docs/models` / `https://console.groq.com/docs/rate-limits` |
| **openai / `gpt-4o-mini`** | OpenAI REST (`https://api.openai.com/v1`) | Text, JSON, Strict `json_schema` (`strict: true`) | `128K` / `16K` | Multilingual | `$0.15` / `$0.60` (cached `$0.075`) | Paid Tier 1–5; Account tier/RPM/TPM: `OWNER_VERIFICATION_REQUIRED` | Function calling | Commercial OK. **No training** on API data by default; up to 30d abuse monitoring (ZDR on enterprise). | `https://openai.com/api/pricing` / `https://platform.openai.com/docs/guides/structured-outputs` |
| **openai / `gpt-4.1-mini`** *(or `gpt-4.1-nano`)* | OpenAI REST (`https://api.openai.com/v1`) | Text, JSON, Strict `json_schema` (`strict: true`) | `~1M` | Multilingual | `~$0.40` input (`gpt-4.1-mini`); `nano` lower — verify exact SKU rate | Paid Tier 1–5; Account tier: `OWNER_VERIFICATION_REQUIRED` | Function calling | Same OpenAI API privacy & commercial policy (no training by default; 30d transient safety log). | `https://platform.openai.com/docs/models` |
| **openrouter / `:free` & low-cost routed models** *(e.g. `openrouter/free` disallowed for prod; explicit `<vendor>/<model>:free` or paid)* | OpenAI-compat (`https://openrouter.ai/api/v1`) | Text, JSON, `json_schema` (endpoint-dependent; enforce `require_parameters: true`) | Model-dependent | Model-dependent | `$0.00` (`:free` SKUs) or upstream per-1M | Free `:free` rotating catalog + Paid credits; Account credits/limits: `OWNER_VERIFICATION_REQUIRED` | Model-dependent | **Varies by upstream provider!** Must enforce `zdr: true` / `data_collection: "deny"` & `allow_fallbacks: false`; commercial terms depend on upstream model license. | `https://openrouter.ai/docs/features/provider-routing` / `https://openrouter.ai/docs/features/privacy-and-logging` |
| **cohere / `command-r-08-2024`** *(or `command-r7b-12-2024`)* | Native Cohere v2 (`https://api.cohere.com/v2/chat`) | Text, JSON, JSON Schema (`response_format`, `to_cohere_json_schema`) | `128K` | Multilingual (23+ langs) | `command-r`: `~$0.15`/`$0.60`; `r7b`: `~$0.0375`/`$0.15` | **Trial Key:** Free, **1,000 calls/month, ~20 RPM, NON-COMMERCIAL ONLY**; **Production Key:** Paid (~500 RPM). Key type: `OWNER_VERIFICATION_REQUIRED` | `strict_tools=True` | Trial keys **prohibited for production/commercial use**. Production keys governed by enterprise privacy (ISO 27001; Model Vault ZDR). | `https://docs.cohere.com/docs/rate-limits` / `https://cohere.com/pricing` |
| **nvidia / NIM hosted models** *(e.g. `meta/llama-3.3-70b-instruct`, `nvidia/nemotron-...`)* | OpenAI-compat (`https://integrate.api.nvidia.com/v1`) | Text, JSON (schema support varies by NIM container) | Model-dependent | Model-dependent | Free Prototyping Tier (no static credits); Production requires **NVIDIA AI Enterprise** (~$4,500/GPU/yr) or cloud partner | Free Developer Program (~40 RPM baseline, dynamic, no increase). Account license: `OWNER_VERIFICATION_REQUIRED` | Model-dependent | **Free hosted tier prohibits commercial/production use.** Commercial deployment requires NVIDIA AI Enterprise license or paid partner endpoint. | `https://build.nvidia.com` / `https://docs.api.nvidia.com/nim/` |

### Recommended Economical Model Shortlist (Pending Owner Entitlement Verification)
1. **Default Primary:** `gemini:gemini-2.5-flash-lite` (`$0.10`/`$0.40` per 1M, 1M context, native JSON Schema) alongside existing `gemini:gemini-3.5-flash-lite` (`$0.30`/`$2.50`).
2. **Commercial Secondary (Strict Schema):** `openai:gpt-4o-mini` (`$0.15`/`$0.60` per 1M, 128K context, `strict: true` JSON Schema).
3. **High-Speed Open-Weight Secondary:** `groq:llama-3.3-70b-versatile` (or `gpt-oss-20b` once exact SKU pricing/tier verified).
4. **Native-Adapter Commercial Secondary:** `cohere:command-r-08-2024` / `cohere:command-r7b-12-2024` *(only if Production key is confirmed; Trial keys blocked from production)*.
5. **Conditional / Restricted:** `openrouter` (only with explicit model ID, `allow_fallbacks: false`, `require_parameters: true`, `data_collection: "deny"`, `zdr: true`) and `nvidia` (prototyping/benchmark only unless NVIDIA AI Enterprise license is verified).

---

## 3. Unified Provider Contract (`Mission 3`)

Extend existing `sales_engine/llm_gateway/` without creating a competing gateway:
- **Provider & Model Selection (`ModelCatalog` + `ProviderRegistry`):**
  - Register explicit `ProviderEndpointConfig` entries per provider (`base_url`, `allowed_hosts`, `env_var`, `transport_kind` = `"openai_compatible"` | `"cohere_v2"`).
  - Never route non-OpenAI providers to `https://api.openai.com/v1` (fixes current `build_analysis_gateway` `else:` fallback bug).
- **Native Parameter & Schema Normalization:**
  - OpenAI / Gemini / Groq / OpenRouter: `response_format` (`json_schema` vs `json_object` per `model_capabilities`).
  - Cohere: route through `CohereProvider` + `to_cohere_json_schema` (`output_schemas.py`).
  - OpenRouter: always inject `"provider": {"allow_fallbacks": false, "require_parameters": true, "data_collection": "deny", "zdr": true}` and record both `requested_model` and `actual_upstream_provider` / `response.model` in `LLMResponse.metadata`.
- **Reliability, Errors & Independent Cooldown:**
  - Generalize `gemini_reliability.py` into a provider-agnostic `ProviderReliabilityPolicy` + `ProviderCooldownRegistry` keyed by `(provider_id, model, sha256_prefix(api_key))`.
  - One provider's 429/503 cooldown never blocks or triggers automatic fallback to another provider.
- **No Silent Paid Routing or Substitution:**
  - Reject unapproved model IDs, missing pricing contracts, or `:free` -> paid silent upgrades.

---

## 4. Financial, Quota & Cumulative Budget Design (`Mission 4`)

- **Preserve Global Policy (`BudgetLedger` / `BudgetPolicyConfig`):** `USD 1.00/day`, `USD 15.00/month`, `USD 0.10/request` remain intact. The future `USD 0.15` company ceiling **never** raises the `USD 0.10` per-request limit.
- **Future Cumulative Company Authorization Levels (Config Design Only):**
  - `STANDARD`: `USD 0.010`
  - `EXTENDED`: `USD 0.025`
  - `DEEP`: `USD 0.050`
  - `ADVANCED_MULTI_AI`: `USD 0.150`
- **Single Company Cycle Invariant:** One active `research_budget_cycles` row per `candidate_id` spans all provider changes, model changes, snapshot updates, missing-field runs, cross-verification, and retries/resumes. Changing provider/model **never** resets existing `confirmed_cost_micro_usd` or `reserved_exposure_micro_usd`.
- **Four Distinct Accounting Dimensions:**
  1. `actual_billed_cost_micro_usd` (confirmed provider charge; `$0` on verified free/trial tier)
  2. `paid_price_equivalent_micro_usd` (list-price shadow cost for quota/value comparison)
  3. `confirmed_token_usage` (`input_tokens`, `output_tokens`)
  4. `uncertain_financial_exposure_micro_usd` (timed-out / unconfirmed requests; never silently replayed on another provider or released without explicit operator approval)
- **Quota & Under-Reservation Safety:** Free/trial tiers (`VERIFIED_FREE_TIER` / `VERIFIED_COHERE_TRIAL`) must be explicitly verified, never assumed from API key presence. Retain Commit 69 reservation ceilings and existing unresolved reservations.

---

## 5. Operator UI Design (`Mission 5`)

1. **Future Administration Page — `AI Providers & Models`:**
   - Displays all 6 providers: DPAPI/env config status, verified model list, account/billing tier (`Paid` / `Free` / `Trial` / `Unverified`), pricing & quota provenance, global/company budget settings, live cooldown state, and explicit manual diagnostic controls (no auto-probe on page load).
2. **Future Research Review Controls:**
   - Six provider selection buttons + provider/model dropdowns, estimated request cost, remaining cumulative company budget (`$0.15` max tier), provider quota availability, and explicit **Analyze** button.
   - **Four Research Modes:** `1. Full Research`, `2. Missing Fields` *(Default)*, `3. Selected Fields`, `4. Cross-Verification`.
   - If no prior usable research exists when `Missing Fields` is selected, display clear guidance explaining that initial Full Research is required first.
   - Selecting a provider/model **never** dispatches a request.
3. **Future Discovery Controls:**
   - Search Engine: `Brave Search` (kept strictly separate from LLM generation).
   - Analysis Provider & Analysis Model selectors.
   - Assessment Mode: `Local` / `AI-assisted` / `Hybrid` *(Default: `Hybrid`)*.

---

## 6. Multi-Model Research & Verification Design (`Mission 6`)

- Reuse saved `ResearchSnapshot`, selected `PageEvidence`, and `AnalysisChunkRecord` checkpoints.
- Support operator-initiated follow-up runs with a different `(provider_id, model)` while preserving:
  - Previously confirmed/approved 13-field values (never auto-overwritten; secondary outputs remain proposals until operator approval).
  - Explicit distinction between: confirmed evidence, missing fields, conflicting proposed values, failed attempts, uncertain usage, and new verified evidence.
  - Full provenance per proposal: `provider`, `model`, `execution_id`, `source_urls`, `snapshot_id`, `knowledge_ref`, and token/cost usage.
  - **No silent uncertain replay** across providers and **no model-voting-only factual truth** (evidence excerpt grounding remains mandatory).

---

## 7. `PHASE-02M` Implementation Roadmap (`Mission 7`)

| Milestone | Scope | Key Deliverables |
| :--- | :--- | :--- |
| **`02M-01`** *(Completed)* | Provider Inventory & Capability Audit | This roadmap (`docs/PHASE_02M_MULTI_PROVIDER_ROADMAP.md`) + `PROGET IMPIANTI` benchmark registration. |
| **`02M-02`** *(Completed — Mock Verified)* | Unified Provider Gateway | Implemented `sales_engine/llm_gateway/six_provider_registry.py`, wired `build_analysis_gateway` for all 6 providers (`OpenAIProvider` + native `CohereProvider`), hardened OpenRouter `allow_fallbacks=false` + `require_parameters=true` + `data_collection="deny"` + upstream provenance, isolated multi-provider cooldowns, and fail-closed entitlement/pricing/commercial admission gates. |
| **`02M-03`** *(Completed — Mock & Unit Verified)* | Provider-Aware Budget & Quota | Implemented `sales_engine/llm_gateway/provider_governance.py`, 4th cumulative tier `ADVANCED_MULTI_AI` (`USD 0.150`) in `research_budget.py` (default remains `STANDARD` `USD 0.010`; global `USD 1.00/day`, `15.00/mo`, `0.10/req` preserved), versioned `ModelPricing` + `get_strict_model_pricing`, 6-dimension accounting (`confirmed_tokens`, `paid_equivalent`, `actual_billed=None` when unknown, `reserved`, `uncertain`, `quota`), `ProviderQuotaStore` (rolling/calendar/shared-group/unknown-blocking), `FREE_ONLY`/`PAID_AUTHORIZED`/`DISABLED` policies, `evaluate_pre_dispatch_admission`, and prepared read-only UI contracts (`build_admin_providers_view`). |
| **`02M-04`** *(Completed — TestClient & Runtime Admission Verified)* | Provider & Model Selection UI | Implemented Administration `AI Providers & Models` (`/sales/admin/ai-providers` + `ProviderAccountStore` draft vs active), Research Review 6-provider buttons/dropdowns/transport/modes + 4 budget tiers (`$0.010`–`$0.150`) + read-only `/research/preview-estimate` (using single authoritative `compute_provider_request_estimate_micro_usd` + `get_strict_model_pricing`), Discovery `Brave` + `Analysis Provider/Model` + `Assessment Mode` (`LOCAL`, `HYBRID`, `AI_ASSISTED`), and wired `evaluate_pre_dispatch_admission()` + `ProviderQuotaStore.record_usage()` into `execute_company_analysis()`. |

### 7.3 `PHASE-02M-04` Runtime Admission Call Chain, Supported vs Prepared Modes & QA Limitations
- **Runtime Call Chain:** Authenticated operator submission (`POST /sales/candidates/{id}/analyze`) -> CSRF + governance + snapshot-domain compatibility + tampered-model check + `verify_analysis_auth_token()` -> `execute_company_analysis()` -> research-mode guard -> `evaluate_pre_dispatch_admission()` (`ProviderAccountStore`, `UsagePolicy`, uncertain-replay lock, `validate_provider_model_admission`, `compute_provider_request_estimate_micro_usd`, `$0.10/req` global cap, company cumulative cap, independent cooldown, `ProviderQuotaStore.check_quota_admission`) -> `build_analysis_gateway()` -> `gw.generate()` -> `quota_store.record_usage()`.
- **Supported vs Prepared Modes:**
  - Research: `FULL_RESEARCH` and `MISSING_FIELDS` (when prior research exists) are wired; `SELECTED_FIELDS` (`PHASE-02D-01`) and `CROSS_VERIFICATION` (`PHASE-02M-05`) are visibly marked unavailable and fail closed without silent substitution.
  - Discovery: `LOCAL` deterministic scoring & `Dry Run` are active; `AI_ASSISTED` and `HYBRID` live execution are visibly marked unavailable and fail closed without silent substitution.
- **Provider Activation Prerequisites:** Non-Gemini providers remain `DISABLED` / commercially blocked until owner-verified entitlement, pricing, privacy/ZDR, and quota bounds are satisfied.
- **Browser QA Limitation:** Verified via authenticated FastAPI `TestClient` and mocked provider/HTTP execution; live browser DOM click-through was not run (server startup prohibited).

### 7.4 `PHASE-02D-01` Incremental Budget-Aware Research Notes
- **Incremental Ceilings:** `INITIAL <= 20` pages, `SUPPLEMENTARY <= 20` additional pages, `<= 40` distinct pages across `research_plans`; supplementary batches require explicit operator continuation (`Analyze Additional Selection`).
- **Modes:** `FULL_RESEARCH` and `MISSING_FIELDS` (early-stop when target fields are sufficient) are active; `SELECTED_FIELDS` and `CROSS_VERIFICATION` remain unavailable until `PHASE-02M-05`.
- **Atomic Per-Attempt Admission:** `evaluate_pre_dispatch_admission()` + `ProviderQuotaStore.reserve_quota_slot()` + `ResearchBudgetStore.reserve_attempt()` + `BudgetLedger.reserve()` execute on every attempt including internal provider retries; Budget Panel uses the same `estimate_analysis_preflight()` micro-USD estimator.

### 7.5 `PHASE-02M-05` Multi-Provider Research, Field-Level Completion & Cross-Verification
- **Four Active Research Modes:** `FULL_RESEARCH`, `MISSING_FIELDS` (default), `SELECTED_FIELDS` (validated against `RESEARCH_13_FIELDS`), and `CROSS_VERIFICATION` (saved snapshot evidence only; never implies external search) each inject distinct task instructions (`build_mode_task_instructions()`) and never silently substitute modes.
- **Provider Switching & Checkpoint Compatibility:** Operators can switch across the 6 providers on the same saved snapshot and cumulative budget cycle without recrawling or resetting cycles; `request_fingerprint` binds `(provider, model, transport, research_mode, requested_fields, evidence_ids, chunk_hash, snapshot_checksum)` so Gemini checkpoints are never misrepresented as Groq/OpenAI checkpoints.
- **Field Proposals, Consolidation & Cross-Verification:** `provider_field_proposals` persists immutable provider-specific proposals; `consolidate_field_proposals()` distinguishes `NEW_SUPPORTED_VALUE`, `ADDITIONAL_SUPPORT`, `CONFLICTING_VALUE`, `INSUFFICIENT_EVIDENCE`, `UNSUPPORTED_CLAIM`, and `OPERATOR_APPROVED`, deduplicating identical `(source_url, source_content_sha256)` sources and requiring explicit operator acceptance (`/research/accept-proposal`).
- **Retained Open Acceptance & Blocker Items:** Native Gemini live verification, non-Gemini account entitlements, real browser UI QA, `AI_ASSISTED`/`HYBRID` Discovery runtime implementation and safety, selector late-page coverage, browser rendering security blocker, alias-aware governance checks, and historical financial exposure remain explicitly tracked.

### 7.2 `PHASE-02M-03` Financial Admission Formula & Governance Notes
- **Conservative Cumulative Admission Formula:** `effective_exposure_micro = confirmed_paid_equivalent_micro + active_reserved_micro + uncertain_exposure_micro`. Even verified `FREE` tier usage counts paid-price equivalent toward the cumulative company ceiling so Free Tier never weakens financial safety.
- **Global vs Company Ceiling:** `ADVANCED_MULTI_AI` (`USD 0.150`) is an explicit operator-authorized cumulative company ceiling — it **never** overrides the global `USD 0.10/request` (`BudgetLedger`) limit or auto-upgrades after provider failure.
- **Quota Tracking Limitation:** `ProviderQuotaStore` tracks **local observed usage** (`local_observed_only=True`) and cannot guarantee remaining account-wide quota if external clients share the same provider account/project. Unknown required quota bounds block uncontrolled live dispatch (`UNKNOWN != unlimited`).
- **Historical Exposure Preservation:** Unresolved legacy under-reservation cases (`FAYAT`, `BRAWO`, `GROUPE FAUCHE`, `LYLIAN OLLIVIER`, `BAMA Studio`) and `PROGET IMPIANTI` (`cyc_63e7ec2e7b1c`, `USD 0.009604` uncertain exposure) remain strictly protected; upgrading to `ADVANCED_MULTI_AI` or switching provider never releases or bypasses uncertain replay rules.

### 7.1 `PHASE-02M-02` Six-Provider Implementation & Activation Matrix
*(Mocked HTTP transport verified only — zero live provider calls executed.)*

| Provider | Adapter / Transport | Mocked Runtime Status | Pricing & Capability Prerequisites | Entitlement & Commercial Prerequisites | Live Activation Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Google Gemini** | `OpenAIProvider` (`openai_compatible`) + prepared `gemini_native` | `IMPLEMENTED` / `MOCK_VERIFIED` | `gemini-3.5-flash-lite` & `2.5-flash-lite` priced | Operational baseline (`GEMINI_API_KEY`) | **Operational Baseline** (unchanged) |
| **OpenAI** | `OpenAIProvider` (`openai_compatible`) | `IMPLEMENTED` / `MOCK_VERIFIED` | `gpt-4o-mini` priced; `gpt-4.1-mini` output price `UNKNOWN` | `OWNER_VERIFICATION_REQUIRED` (account tier & credits) | `LIVE_VERIFICATION_PENDING` |
| **GroqCloud** | `OpenAIProvider` (`openai_compatible`, `api.groq.com`) | `IMPLEMENTED` / `MOCK_VERIFIED` | SKU pricing `UNKNOWN` (blocks live dispatch) | `OWNER_VERIFICATION_REQUIRED` (Free vs Developer tier) | `LIVE_VERIFICATION_PENDING` |
| **OpenRouter** | `OpenAIProvider` (`openai_compatible`, `openrouter.ai`) + `allow_fallbacks=false`, `require_parameters=true`, `data_collection=deny` | `IMPLEMENTED` / `MOCK_VERIFIED` | `openai/gpt-4o-mini` priced | `OWNER_VERIFICATION_REQUIRED` (credits + ZDR/upstream policy) | `LIVE_VERIFICATION_PENDING` |
| **Cohere** | Native `CohereProvider` (`cohere_v2`, `api.cohere.com/v2`) + `to_cohere_json_schema` | `IMPLEMENTED` / `MOCK_VERIFIED` | `command-r-08-2024` priced | **Production key required** (Trial keys 1K/mo non-commercial) | `COMMERCIAL_ACTIVATION_BLOCKED` |
| **NVIDIA NIM** | `OpenAIProvider` (`openai_compatible`, `integrate.api.nvidia.com`) | `IMPLEMENTED` / `MOCK_VERIFIED` | Schema & pricing `UNKNOWN` | **NVIDIA AI Enterprise / paid partner required** (Free hosted non-commercial) | `COMMERCIAL_ACTIVATION_BLOCKED` |
| **`02M-04`** | Provider & Model Selection UI | Admin `AI Providers & Models` page, Research Review 6-provider selector + 4 modes (default `Missing Fields`), Discovery `Hybrid` + Brave controls. |
| **`02M-05`** | Multi-Model Research & Verification | Missing-field targeting, cross-verification proposal comparison UI, per-proposal provenance, non-overwrite guarantees. |
| **`02M-06`** | Provider Quality, Reliability & Cost Benchmark | Controlled 6-provider benchmark execution (requires separate owner authorization & financial bounds). |

---

## 8. Future Six-Provider Benchmark Plan (`Mission 8`)

*Not executed in `02M-01`. Requires separate owner authorization and verified financial bounds.*
- **Test Fixture:** Identical synthetic multi-page engineering company evidence & 13-field + qualification task contracts.
- **Measured Metrics (12):**
  1. Valid structured JSON output rate
  2. Correct 13-field extraction accuracy
  3. Missing-field completion rate
  4. Evidence excerpt grounding rate
  5. Unsupported/hallucinated factual claim rate
  6. Multilingual extraction quality (IT/EN/DE/FR/NL)
  7. Company qualification accuracy
  8. End-to-end request latency
  9. Input/output token consumption
  10. Actual billed cost & paid-price equivalent cost
  11. Rate-limit (`429`/`503`) behavior & retry/cooldown adherence
  12. Provider/model availability & schema compliance

---

## 9. `PHASE-02E` Traceability Prerequisite (Completed)

- Implemented auditable Research Commits & Evidence/Token/Cost traceability (`sales_engine/research/research_commits.py`, additive `company_analysis_records` columns, `execute_company_analysis()` dispatch tracking, and read-only `#research-commits-history` UI in `company_research_review.html`) so `PHASE-02M-06` benchmarks can inspect exact dispatched evidence, retry history, and historical costs without double counting or live-price recomputation.

---

## 10. `PHASE-02M-06A` Six-Provider Benchmark Foundation (Completed, Mock-Verified Only)

- Implemented [provider_benchmark.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/provider_benchmark.py) and [PHASE_02M_06_PROVIDER_BENCHMARK.md](file:///C:/Sales-AI-Dev/SalesAI/docs/PHASE_02M_06_PROVIDER_BENCHMARK.md) with `8` frozen multilingual fixtures (`IT/EN/DE/FR/NL`), configurable `25/25/15/10/10/10/5` deterministic scoring, six-provider readiness matrix, and separate `PHASE-02M-06B` live execution bounds (`live_execution_authorized = False`).
- Fixed `research_commits.py` so `CONFIRMED` reservation settlement (`confirmed_micro_usd`) reports `paid_equivalent_cost_usd` without being misrepresented as `actual_billed_cost_usd` (`UNKNOWN`).
- **PHASE-02F-03B-01:** Enforced explicit Discovery spending authorization (`DiscoveryBudgetStore`) and atomic `ProviderQuotaStore` + `BudgetLedger` + `DiscoveryBudgetStore` per-attempt reservations before `gw.generate(req)` in `AI_ASSISTED`/`HYBRID` Discovery (single-worker local mode required; `actual_billed_cost_usd` stays `UNKNOWN`). Next: `PHASE-02F-03B-02`.
