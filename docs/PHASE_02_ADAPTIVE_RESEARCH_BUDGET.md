# PHASE 02 — STAB-05C-FIN: Adaptive Research Budget, Multi-Provider Continuation & Final Release Gates

## 1. Executive Summary

`STAB-05C-FIN` closes the remaining financial usability, pending-chunk preflight accuracy, partial research resume, and manual multi-provider continuation gaps identified before Phase 2 operational cutover, while preserving every prior `STAB-05B-R` and `STAB-05C-FIX` safety invariant (`PRE-01` through `PRE-06`).

- **Legacy Compatibility:** Existing `$0.050` `DEEP` authorizations and all active global caps (`$1.00` daily, `$15.00` monthly, `$0.10` per-request) remain **unchanged** (`v1_legacy_baseline` stays `ACTIVE` by default; `v2_adaptive_proposed` is never auto-activated in Operations).
- **Zero Live Spend:** All verification was executed offline against disposable SQLite clones and `httpx.MockTransport` counting gateways (`$0.00` external API expenditure).
- **Operations Untouched:** Production repository (`Sales-AI\SalesAI`, HEAD `f2afbd881fd3638d886124ed679cb6b8c9d04dcf`), port `8000`, operational databases, and Launcher were not modified.

---

## 2. 2979 Studio Incident Forensics (`cand:domain:2979studio.com`)

Read-only forensic reconstruction across Operations `sales_outreach.db`, `research_cache.sqlite3`, and `llm_usage.db` for `cand:domain:2979studio.com` (`snap_a0cb1ea7cae04c97`, `cyc_4c44ee825658`):

### 2.1 Exact Micro-USD Exposure Reconstruction

- **Zero duplicates, zero orphans, zero cross-DB double counting:** Every reservation in `research_cache.sqlite3` paired 1:1 with `llm_usage.db`.
- **Origin of `$0.026808` (`26,808` micro-USD) Historical Uncertain Exposure:**
  1. `res_6ebb912acb1043` (`an_c28bcafb835f:c2:a1`): `8,626` micro-USD — post-dispatch HTTP 503 (`TRANSIENT_PROVIDER_UNAVAILABLE`), provider billing `UNKNOWN`.
  2. `res_41ed9d92629e4b` (`an_c28bcafb835f:c2:a2`): `8,626` micro-USD — post-dispatch HTTP 503 (`TRANSIENT_PROVIDER_UNAVAILABLE`), provider billing `UNKNOWN`.
  3. `res_c1e54fb0025544` (`an_e8292667bf85:c1:a1`): `9,556` micro-USD — post-dispatch HTTP 503 (`TRANSIENT_PROVIDER_UNAVAILABLE`), provider billing `UNKNOWN`.
  - Sum: `8,626 + 8,626 + 9,556 = 26,808` micro-USD (`$0.026808`). **Classification:** `EXPECTED_POLICY_BEHAVIOR` (fail-closed preservation of post-dispatch uncertain exposure; never silently released).
- **Reported Incident State (at `$0.050` DEEP ceiling):**
  - Confirmed: `5,407 + 4,337 + 5,851 = 15,595` micro-USD (`$0.015595`).
  - Uncertain: `26,808` micro-USD (`$0.026808`).
  - Available: `50,000 - 15,595 - 26,808 = 7,597` micro-USD (`$0.007597`) < Chunk 2 estimate (`9,209` micro-USD) -> `RESEARCH_BUDGET_EXHAUSTED` (`EXPECTED_POLICY_BEHAVIOR`).
- **Legitimate Subsequent Operational Progress:** Operator explicitly upgraded `cyc_4c44ee825658` to `ADVANCED_MULTI_AI` (`$0.150`) and completed the remaining chunks without re-dispatching earlier completed chunks (`$0.030175` confirmed, `$0.026808` uncertain unchanged, `20/40` verified analyzed pages).

### 2.2 Estimate Discrepancy (`$0.009085` vs `$0.009209` vs `$0.009453`)

- `$0.009085` = full-selection average per chunk (`$0.036340 / 4`).
- `$0.009209` = actual serialized Chunk 2 prompt estimate.
- `$0.009453` = `preview-estimate` approximation using `total_context_chars // chunks_count + 1250 + schema_chars`.
- **Fix (`CONFIRMED_DEFECT`):** `partition_snapshot_into_chunks()` now attaches `evidence_ids` per chunk; `estimate_analysis_preflight()` accepts `completed_evidence_ids` and computes `next_attempt_serialized_chars` and `estimated_next_attempt_micro_usd` from the **actual first pending chunk**, and `preview_research_estimate_action` passes `next_attempt_serialized_chars` directly to `evaluate_pre_dispatch_admission()`.

### 2.3 Additional 2979 Studio Findings (Section 13)

| ID | Finding | Classification | Resolution |
| :--- | :--- | :--- | :--- |
| 13A | `"corso Anno: 2026 Luogo: Venezia info, Italy"` vs Padova `/contatti/` HQ | `CONFIRMED_DEFECT` | Added `"anno:"`, `"luogo:"`, `"stato:"`, `"committente:"`, `"superficie:"` to `DISALLOWED_ADDRESS_WORDS` in `company_research_service.py`; Padova HQ grounded without overwriting approved fields. |
| 13B | `company_name`, `official_website`, `business_activities` quarantined despite supported values | `CONFIRMED_DEFECT` | Enhanced `verify_field_evidence_excerpts()` to search `title + meta_description + cleaned_text`, validate canonical host for `official_website`, and require every non-trivial segment (`>= 18` chars) of ellipsis-joined (`...`) excerpts to appear verbatim. Strict quarantine for ungrounded claims remains enforced. |
| 13C | Non-`www` homepage in supplementary recommendations | `ALREADY_FIXED` | Resolved in `STAB-05B-R` via `body_content_sha256` deduplication while preserving distinct URL provenance. |
| 13D | Remaining Authorization `UNKNOWN` vs available | `ALREADY_FIXED` | Resolved in `STAB-05B-R` authoritative ledger reporting. |
| 13E | `Successfully Analyzed: 20/40` reconciliation | `ALREADY_FIXED` | `PRE-01` authoritative completed-chunk resolver + `plan_id` / `research_mode` scoping verifies exact completed pages (9/40 at 18:38 UTC, 20/40 after operator completed chunks 3 & 4). |

---

## 3. Configurable Versioned Research Budget Policy & UI

- **Additive Startup Schema (`research_budget.py`):**
  - Tables `research_budget_policies` and `research_budget_policy_audit`, plus additive `policy_version` column on `research_budget_cycles` and `research_budget_authorizations`.
  - Automatically initialized during `ResearchSnapshotStore._init_db()` (idempotent; zero private migration helpers required).
  - Seeds `v1_legacy_baseline` (`STANDARD=$0.010`, `EXTENDED=$0.025`, `DEEP=$0.050`, `ADVANCED_MULTI_AI=$0.150`, `max_custom_cap=$0.500`, `global_daily=$1.00`, `global_monthly=$15.00`, `per_request=$0.10`) as `ACTIVE` only when no active policy exists.
  - Proposed `v2_adaptive_proposed` presets (`$0.050 / $0.100 / $0.150 / $0.250 / $0.500` + `CUSTOM`) are **draft-only** and require explicit admin save + `CONFIRM` activation with audit reason.
- **Global Financial Administration (`GET /sales/admin/financial-governance`, `POST .../policy/draft`, `POST .../policy/activate`):**
  - Admin-only, CSRF-protected, separates `DRAFT` from `ACTIVE`, validates integer micro-USD bounds (`<= HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD`), and records full audit provenance.
- **Operator Durable Research Budget Card (`company_research_review.html`, `POST .../research/budget-upgrade`):**
  - Displays Policy Version badge, Confirmed API Cost, **Active Reserved Exposure**, **Historical Uncertain Exposure (Billing UNKNOWN)**, Remaining Authorization, Est. Next-Attempt Cost, Est. Remaining-Plan Cost, Est. Max Bounded Retry Exposure, and Recommended Additional Authorization.
  - Supports dynamic preset upgrades + explicit **Custom Cumulative Ceiling** (`target_level=CUSTOM`, `custom_cap_usd`, `step="0.001"`, `confirm_upgrade=CONFIRM`, mandatory reason) with clear warning that the ceiling **includes all historical exposure** and never dispatches AI automatically.
  - When remaining plan exceeds available budget, displays explicit operator choices (`A` continue affordable portion, `B` authorize higher ceiling, `C` reduce evidence, `D` switch provider, `E` cancel).

---

## 4. Partial Research Resume & Manual Multi-Provider Continuation

- **Plan/Mode Isolation:** `ResearchSnapshotStore.resolve_verified_analyzed_evidence()` supports optional `plan_id` and `research_mode` scoping so distinct research plans on the same snapshot are never conflated.
- **Cross-Provider Checkpoint Reuse:** `list_completed_chunks_for_snapshot()` and `execute_company_analysis()` reuse compatible `COMPLETED` chunks (exact same `snapshot_checksum`, `schema_version`, `prompt_version`, and evidence set) when `research_mode != "CROSS_CHECK"`, allowing an operator to switch manually across the 6 authorized providers without re-dispatching already-analyzed pages.
- **Completion Accounting:** `genuinely_completed_chunk_indices` includes verified reused checkpoints in `valid_reusable_chunks`, ensuring cross-provider resumed analyses accurately reach `SUCCESS` when all chunks complete.
- **Strict Non-Fallback:** Zero silent fallback, zero automatic provider rotation, zero automatic activation.

---

## 5. Provider Readiness Register (Section 11 — Zero Live Probes Executed)

All six registered providers in `SIX_PROVIDER_SPECS` remain **fail-closed (`DISABLED` / unverified)** until explicit owner authorization and live verification.

| Provider ID | Env Var (Redacted Status) | Supported Models / Transport | Structured Output | Pricing & Quota Status | Blocking Reason | Activation Prerequisites |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `gemini` | `GEMINI_API_KEY` (check via Control Center; redacted) | `gemini-3.5-flash-lite`, `gemini-2.5-flash` (`openai_compatible` / `native`) | JSON Schema supported | Pricing catalogued; verified account tier & RPM/TPM/RPD required | External HTTP 503 (`DTA-01`) + explicit account-tier / entitlement confirmation | Confirm paid/free tier & billing status in Google AI Studio; set verified RPM/TPM/RPD in Provider Admin; activate draft |
| `groq` | `GROQ_API_KEY` (redacted) | `llama-3.3-70b-versatile` (`openai_compatible`) | JSON Object / Schema (model-dependent) | Pricing catalogued; account tier & TPM/RPD unverified | `DISABLED` / `entitlement_verified=False` | Confirm GroqCloud commercial/privacy tier & rate limits; configure in Provider Admin; activate draft |
| `openai` | `OPENAI_API_KEY` (redacted) | `gpt-4o-mini`, `gpt-4.1-mini` (`openai_compatible`) | Strict JSON Schema supported | Pricing catalogued; org tier & spend cap unverified | `DISABLED` / `entitlement_verified=False` | Confirm OpenAI API billing tier & zero-data-retention/privacy policy; configure verified quotas; activate draft |
| `openrouter` | `OPENROUTER_API_KEY` (redacted) | `openai/gpt-4o-mini`, routed models (`openai_compatible`) | Model-dependent JSON Schema | Routing markup & provider privacy routing must be verified | `DISABLED` / `entitlement_verified=False` | Confirm OpenRouter credit balance, allowed upstream privacy providers, and exact per-1M pricing; activate draft |
| `cohere` | `COHERE_API_KEY` (redacted) | `command-r-08-2024` (`native` / `openai_compatible`) | JSON Schema supported | Pricing catalogued; production tier & commercial terms unverified | `DISABLED` / `entitlement_verified=False` | Confirm Cohere production key (non-trial), commercial/privacy eligibility, and quotas; activate draft |
| `nvidia` | `NVIDIA_API_KEY` (redacted) | `meta/llama-3.3-70b-instruct` (`openai_compatible`) | JSON Object / Schema (model-dependent) | NIM credit/commercial pricing must be verified | `DISABLED` / `entitlement_verified=False` | Confirm NVIDIA NIM commercial license/entitlement, pricing, and RPM/TPM quotas; activate draft |

### Bounded One-Company Live Verification Procedure (For Post-Cutover Owner-Authorized Execution)

1. Verify `EMAIL_SEND_ENABLED=false` and confirm global caps (`$1.00` daily / `$15.00` monthly / `$0.10` per-request).
2. In **Provider Administration**, save a draft for **one** target provider with verified account tier, commercial/privacy flags, exact approved model, and conservative quotas, then activate with explicit audit reason.
3. Select **one** low-risk company with an existing complete snapshot and a `STANDARD` (`$0.010`) or `EXTENDED` (`$0.025`) ceiling.
4. Run `Preview Estimate` (`GET /research/preview-estimate`) and verify `pricing_known=true`, `NEXT_ATTEMPT_ELIGIBLE` or `FULL_PLAN_AFFORDABLE`, and exact next-chunk cost.
5. Dispatch **one** bounded analysis (`MISSING_FIELDS`), confirm HTTP 200 reconciliation in `llm_usage.db` & `research_cache.sqlite3`, verify `confirmed_cost_micro_usd` matches provider usage, and confirm zero unexpected retries.
6. Record observed latency, token usage, schema validity, and billing evidence before authorizing broader use.

---

## 6. Post-Deployment Policy Configuration Procedure

1. Complete the `STAB-05C` operational cutover (Operations remains on `v1_legacy_baseline` automatically).
2. Navigate to `/sales/admin/financial-governance` as an authenticated administrator.
3. Review Active Policy (`v1_legacy_baseline`) and Global Limits (`$1.00 / $15.00 / $0.10`).
4. When ready to adopt adaptive presets (`$0.050 / $0.100 / $0.150 / $0.250 / $0.500`), save a `DRAFT` policy (e.g., `v2_adaptive_proposed`), verify all preset values and `max_custom_cap_usd`, and explicitly activate with `CONFIRM` and an audit reason.
5. Verify existing company cycles preserve their historical authorized ceilings and exposure untouched.
