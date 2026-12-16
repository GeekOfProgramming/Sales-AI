# PHASE-02-STAB-05B-R: Consolidated Research Pipeline Stabilization

**Mission:** `PHASE-02-STAB-05B-R` — Incident Investigation, Root-Cause Repair, Financial Safety & Integrated Verification  
**Date:** 2026-12-16  
**Development Workspace:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\SalesAI` (`feature/sales-ai-intelligent-discovery-research`, starting HEAD `f4052203ed9dbff8a4795ab8410ac6d82cb20d4f`)  
**Protected Operations Baseline (READ-ONLY):** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI` (`feature/sales-ai-next-operations`, HEAD `f2afbd881fd3638d886124ed679cb6b8c9d04dcf`, port `8000` untouched and running)  
**External API Expenditure:** `$0.00` (zero live LLM, Brave, provider probe, or website recrawl requests)  
**Policy Flags:** `EMAIL_SEND_ENABLED=false`, manual execution only, no silent provider fallback, no scheduled tasks

---

## 1. Executive Summary & Classification Totals (36 Findings)

Investigation of all 36 reported findings across `dta studio` (`cand:domain:dta-studio.it`), `Studio 12` (`cand:domain:studio12.org`), and `Techno Ingegneria` (`cand:domain:technoingegneria.it`) consolidated the observed incidents into shared architectural root causes using read-only inspection of the four Operations SQLite databases (`sales_outreach.db`, `research_snapshots/research_cache.sqlite3`, `llm_usage.db`, `pybim_knowledge.sqlite3`).

| Classification | Count | Finding IDs |
|---|---:|---|
| `CONFIRMED_DEFECT` | 30 | `DTA-02`, `DTA-05`, `DTA-06`, `DTA-07`, `DTA-08`, `DTA-09`, `DTA-10`, `ST12-01`..`ST12-14`, `TI-01`..`TI-03`, `TI-06`, `TI-08`..`TI-12` |
| `EXPECTED_POLICY_BEHAVIOR` | 3 | `DTA-03`, `DTA-04`, `TI-07` |
| `PARTIALLY_FIXED_IN_DEV` | 1 | `TI-05` |
| `INSUFFICIENT_EVIDENCE` | 1 | `DTA-01` |
| `NEW_REQUIREMENT` | 1 | `TI-04` |
| `ALREADY_FIXED_IN_DEV` | 0 | — |
| **Total** | **36** | `DTA-01`..`DTA-10` (10), `ST12-01`..`ST12-14` (14), `TI-01`..`TI-12` (12) |

### Core Consolidated Root Causes
1. **Stale Session Snapshot Pinning (`ST12-01..06`, `TI-01..03`):** Both cumulative snapshots (`snap_ae7e50afe5254c8a` with 62 pages for Studio 12; `snap_6dfbf1481c6c4adf` with 30 pages for Techno Ingegneria) were persisted in `research_cache.sqlite3`, but `backend/sales_ui/router.py` returned early on `frontier_exhausted` before refreshing `_RESEARCH_SESSION_CACHE`, and `GET /research` preferred `_RESEARCH_SESSION_CACHE` over the authoritative DB snapshot.
2. **Excessive Transient Retry Count & Redundant Duplicate Prompting (`DTA-02`, `DTA-09`, `DTA-03`):** `GeminiRetryPolicy.DEFAULT_MAX_ATTEMPTS` was `5` (causing 5 physical attempts per operator click across 2 runs = 10 dispatches = `+$0.074790` uncertain exposure during an upstream Gemini HTTP 503 outage), compounded by `MANUAL_OVERRIDE` selecting both `https://dta-studio.it/` and `https://www.dta-studio.it/` (identical SHA-256 `ab2100fa...`) without duplicate warning or prompt body deduplication.
3. **Financial & Counter Reporting Drift (`DTA-05..08`, `ST12-12`):** Template field-name mismatch (`available_micro_usd` vs `available_budget_micro_usd`), hardcoded `$0.050 / DEEP` ceiling string, pre-dispatch writes to `research_plans.analyzed_evidence_ids`, `provider_calls_count` storing chunk count instead of physical attempts, and chunk-only preflight eligibility without full-plan affordability distinction.
4. **Selection Cap, Continuation Persistence & Supplementary Deduplication (`ST12-04`, `ST12-06`, `TI-03..06`):** Default `max_total_pages` was `25` instead of `20`, no cross-continuation selection remapping by stable identity/content hash, no UI unsaved-selection dirty guard, and `recommend_supplementary_pages` excluded only `evidence_id` rather than content fingerprints and canonical `www.`/`non-www.` URLs.
5. **Crawler URL Hygiene, Classification & Local Extraction Quality (`DTA-10`, `ST12-07..11`, `ST12-13..14`, `TI-08..12`):** Unresolved JS template URLs (`{{ n.href }}`) entered the crawl queue; portfolio/project addresses contaminated with WordPress ISO-8601 timestamps and author strings were marked `COHERENT_HQ_ADDRESS_IDENTIFIED`; `is_malformed_contact_email("Not Found")` returned `True`; brand word `"Ingegneria"` misclassified `/chi-siamo` as `SERVICES`; case-sensitive `page_type` check and `\n`-only splitting yielded `Business Activities: Not Found`; local heuristics downgraded stored Priority B to C and UI hardcoded AI/HQ validation labels.

---

## 2. Consolidated 36-Finding Traceable Register

| ID | Summary | Classification | Incident Evidence & Actual Root Cause | Ops (`f2afbd8`) vs Dev (`f405220`) | STAB-05B-R Fix (Files / Functions) | Test IDs | Status |
|---|---|---|---|---|---|---|---|
| `DTA-01` | Gemini HTTP 503 (`TRANSIENT_PROVIDER_UNAVAILABLE`) | `INSUFFICIENT_EVIDENCE` | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` (`openai_compatible`, `httpx.Client`, 0 vendor SDK) succeeded with HTTP 200 at `12:57:53`, `13:24:41`, `13:25:00` UTC on 2026-12-16, then returned HTTP 503 across all 11 attempts `14:19:19`–`14:33:43` UTC. Local adapter did not fabricate 503; exact Google backend vs edge intermediary hop is `UNKNOWN` (raw headers not stored). External outage cannot be claimed resolved locally. | Same upstream endpoint & adapter in Ops and Dev. | No claim of external fix; hardened retry/cooldown/accounting around transient 503. | `A41`, `A51` | Verified (External Upstream `UNKNOWN`) |
| `DTA-02` | Five failed attempts (`attempts=5/5`) | `CONFIRMED_DEFECT` | `DEFAULT_MAX_ATTEMPTS = 5` in `gemini_reliability.py` executed 5 physical HTTP dispatches per click (`an_9cd6339e322b`: 5; `an_8a55a9e38561`: 5). `httpx` transport had no explicit `retries=0`. | Both Ops & Dev defaulted to `max_attempts=5`. | Set `DEFAULT_MAX_ATTEMPTS = 2` (1 initial + max 1 auto-retry) in `sales_engine/llm_gateway/gemini_reliability.py`; explicit `httpx.HTTPTransport(retries=0)` in `sales_engine/llm_gateway/providers/openai_provider.py`. | `A41`, `A42`, `A43` | VERIFIED |
| `DTA-03` | Increased uncertain financial exposure (`+$0.074790`) | `EXPECTED_POLICY_BEHAVIOR` | Exact reconstruction: `an_7babbb3b3df1` (`7,129` µUSD) + `an_9cd6339e322b` (`5 × 7,479 = 37,395`) + `an_8a55a9e38561` (`5 × 7,479 = 37,395`) = `81,919` µUSD (`$0.081919`); increase = `74,790` µUSD (`$0.074790`); available = `68,081` µUSD (`$0.068081`). Post-dispatch HTTP 503 billing is `UNKNOWN` so fail-closed `UNCERTAIN_USAGE` is policy-correct; exposure velocity was amplified by `DTA-02` & `DTA-09`. | Policy preserved in Ops & Dev. | Reduced max exposure per run via `DTA-02` (2 attempts max) & `DTA-09` (body dedup); preserved fail-closed `UNCERTAIN` on post-dispatch unknown usage. | `A46`, `A47`, `A48` | VERIFIED |
| `DTA-04` | Potential duplicate reservations | `EXPECTED_POLICY_BEHAVIOR` | All 11 `research_attempt_reservations` (`research_cache.sqlite3`) map 1:1 to 11 `llm_reservations` (`llm_usage.db`) via `global_reservation_id` and `attempt_key`. Zero duplicate reservations per attempt, zero orphans, zero double counting. | 1:1 reservation architecture in Ops & Dev. | Verified deduplication by authoritative reservation ID and added concurrent reservation safety & non-dispatch compensation regression tests. | `A45`, `A47`, `A48` | VERIFIED |
| `DTA-05` | Research History exposure discrepancy (`Remaining Auth: UNKNOWN`) | `CONFIRMED_DEFECT` | `company_research_review.html` read `available_micro_usd` while `get_cycle_status` returned `available_budget_micro_usd`; Research History hid `Uncertain Exposure`; `research_commits.py:167` called `.exists()` on `str` `budget_store.db_path`. | Broken in Ops & Dev (`f405220`). | Added `available_micro_usd` alias & fixed `Path(str(...))` in `sales_engine/research/research_commits.py`; displayed Confirmed, Uncertain Exposure, and Remaining Auth consistently in `backend/sales_ui/templates/company_research_review.html`. | `A48`, `A49` | VERIFIED |
| `DTA-06` | Inconsistent retry counters (`attempts=5/5` vs `provider_calls=1`, `retries=0`) | `CONFIRMED_DEFECT` | `company_analysis_service.py` saved `executed_chunks_count` (`1`) into `provider_calls_count` instead of `physical_attempts_total` (`5`); `research_commits.py` computed `retry_count = len(attempt_views) - len(chunk_views) = 0`. | Broken in Ops & Dev (`f405220`). | Tracked `physical_attempts_total` into `provider_calls_count` (`sales_engine/research/company_analysis_service.py`); computed accurate `physical_attempts_count` & `retry_count` (`sales_engine/research/research_commits.py`) and rendered both in UI. | `A41`, `A42`, `A49` | VERIFIED |
| `DTA-07` | Inconsistent budget ceiling message (`$0.050` at `$0.150` tier) | `CONFIRMED_DEFECT` | `company_research_review.html:745` hardcoded `Maximum ceiling ($0.050 / DEEP) reached` regardless of actual `authorized_cap_usd` (`$0.150 / ADVANCED_MULTI_AI`). | Broken in Ops & Dev (`f405220`). | Replaced hardcoded ceiling string with dynamic `${{ "%.3f"|format(bv.authorized_cap_usd) }} / {{ bv.budget_level }}` in `backend/sales_ui/templates/company_research_review.html`. | `A49` | VERIFIED |
| `DTA-08` | Incorrect successful-analysis counter (`2/40` after failed runs) | `CONFIRMED_DEFECT` | `company_analysis_service.py:1326` wrote selected `current_ev_ids` to `research_plans.analyzed_evidence_ids` BEFORE dispatch, counting failed/uncompleted pages as analyzed. | Broken in Ops & Dev (`f405220`). | Deferred `analyzed_evidence_ids` updates strictly to chunks reaching `chunk_status == "COMPLETED"` in `sales_engine/research/company_analysis_service.py`. | `A39` | VERIFIED |
| `DTA-09` | Duplicate content selection (`dta-studio.it/` + `www.dta-studio.it/`) | `CONFIRMED_DEFECT` | `MANUAL_OVERRIDE` selected `EV_01` and `EV_02` (identical SHA-256 `ab2100fa...`, 4,539 chars) without warning and transmitted duplicate body content to Gemini, increasing chunk estimate from `7,129` to `7,479` µUSD. | Broken in Ops & Dev (`f405220`). | Added `manual_duplicate_warnings` in `sales_engine/research/intelligent_page_selector.py`, UI warning banner in `company_research_review.html`, and payload body deduplication preserving alias URL provenance in `incremental_research.py` & `company_analysis_service.py`. | `A26`, `A24` | VERIFIED |
| `DTA-10` | Invalid JS template URLs (`https://dta-studio.it/{{ n.href }}`) | `CONFIRMED_DEFECT` | `normalize_url` allowed unresolved template placeholders (`{{...}}`) and spaces/control chars into frontier (`EV_03`, `EV_04` failed with `URL can't contain control characters`). | Broken in Ops & Dev (`f405220`). | Added `validate_and_normalize_crawl_url` rejecting `{{`, `{%`, `${`, `<%`, `%7B%7B`, control chars/whitespace, invalid schemes, and fragment-only links before frontier enqueue, recording `rejected_urls_count`/`rejected_urls_reasons` in `sales_engine/research/website_crawler.py`. | `A30` | VERIFIED |
| `ST12-01` | Stale active snapshot (`snap_9a658a359cb94f29` 20p vs `snap_ae7e50afe5254c8a` 62p) | `CONFIRMED_DEFECT` | `router.py:7052` returned early on `frontier_exhausted` before refreshing `_RESEARCH_SESSION_CACHE`, and `GET /research` trusted stale session cache over authoritative DB snapshot. | Broken in Ops & Dev (`f405220`). | Added `get_authoritative_active_snapshot` in `sales_engine/research/research_store.py`; wired `GET /research` to always resolve authoritative DB snapshot and refreshed `_RESEARCH_SESSION_CACHE` before early returns in `backend/sales_ui/router.py`. | `A01`, `A02`, `A04`, `A05`, `A06`, `A07` | VERIFIED |
| `ST12-02` | Missing 42 retrieved pages | `CONFIRMED_DEFECT` | Shared root cause with `ST12-01`: all 62 pages existed in `snap_ae7e50afe5254c8a` in DB but were hidden by stale 20-page session cache. | Broken in Ops & Dev (`f405220`). | Shared fix with `ST12-01` (`get_authoritative_active_snapshot` + `router.py` cache refresh). | `A02`, `A08` | VERIFIED |
| `ST12-03` | Conflicting active snapshot IDs across panels | `CONFIRMED_DEFECT` | Shared root cause with `ST12-01`: Frontier read DB (`62 usable`) while Pipeline/Inventory/Reference URLs read stale session cache (`20 pages`). | Broken in Ops & Dev (`f405220`). | All Research Review components resolve the same authoritative active snapshot in `backend/sales_ui/router.py`. | `A06` | VERIFIED |
| `ST12-04` | Incomplete evidence selection pool (`20 of 20`) | `CONFIRMED_DEFECT` | Shared with `ST12-01`, plus `max_total_pages` defaulted to `25` instead of `20` and inventory visibility needed explicit decoupling from AI selection limit. | Broken in Ops & Dev (`f405220`). | Decoupled full `all_pages_inspector` (`All (62)`) from AI cap (`max_total_pages=20`) in `sales_engine/research/intelligent_page_selector.py` & `router.py`. | `A08`, `A09`, `A10`, `A11`, `A12` | VERIFIED |
| `ST12-05` | Unbalanced evidence classification | `CONFIRMED_DEFECT` | Stale 20-page snapshot hid `/contatti/`, `/team/`, `/lavora-con-noi/` (pages 21–62); brand/navigation words skewed primary categories. | Broken in Ops & Dev (`f405220`). | Full 62-page active snapshot resolution + improved URL-intent & brand-stripped classification in `sales_engine/research/page_classifier.py` & `intelligent_page_selector.py`. | `A10`, `A31` | VERIFIED |
| `ST12-06` | Missing supplementary recommendations | `CONFIRMED_DEFECT` | Stale 20-page snapshot left 0 unexamined pages for supplementary planning; also lacked provisional vs post-analysis labeling. | Broken in Ops & Dev (`f405220`). | Full active inventory feeds `recommend_supplementary_pages` in `sales_engine/research/incremental_research.py` with `PROVISIONAL_RECOMMENDATIONS` vs `POST_ANALYSIS_RECOMMENDATIONS` distinction. | `A28`, `A29` | VERIFIED |
| `ST12-07` | Project location (`via Acqua Saporita`) classified as HQ | `CONFIRMED_DEFECT` | `company_research_service.py` admitted project/portfolio pages (`/portfolio_category/ristrutturazione/`) into HQ `coherent_address_blocks`. | Broken in Ops & Dev (`f405220`). | Excluded project/portfolio pages from HQ address candidates in `sales_engine/research/company_research_service.py`, keeping them strictly as `UNVERIFIED_PROJECT_LOCATION`. | `A33` | VERIFIED |
| `ST12-08` | Address contaminated by metadata (`Studio 12 2022-06-24T10:04:14+02:00 info, Italy`) | `CONFIRMED_DEFECT` | `is_valid_italian_address` accepted ISO-8601 timestamps, author names, and trailing email/`info` fragments. | Broken in Ops & Dev (`f405220`). | Rejected ISO-8601 timestamps, email tokens, and trailing `info`/`pec` metadata in `is_valid_italian_address` (`sales_engine/research/company_research_service.py`). | `A34` | VERIFIED |
| `ST12-09` | Incorrect semantic address validation (`COHERENT_HQ_ADDRESS_IDENTIFIED` + hardcoded `Italy`) | `CONFIRMED_DEFECT` | Shared with `ST12-07`/`ST12-08`: project-only context emitted verified HQ & `Italy` instead of `UNVERIFIED_PROJECT_LOCATION` & `Not Verified`. | Broken in Ops & Dev (`f405220`). | Separated HQ validation from project location; country remains `"Not Verified"` when only project locations exist (`company_research_service.py`). | `A33`, `A34` | VERIFIED |
| `ST12-10` | Inconsistent email noise warning (`Trailing Scraping Noise Detected` on `Not Found`) | `CONFIRMED_DEFECT` | `is_malformed_contact_email("Not Found")` returned `True` because `"@"` was absent from `"Not Found"`. | Broken in Ops & Dev (`f405220`). | Returned `False` for missing sentinel values (`Not Found`, `None`, `null`, `N/A`) in `is_malformed_contact_email` (`backend/sales_ui/router.py`). | `A35` | VERIFIED |
| `ST12-11` | Publication date vs project date | `CONFIRMED_DEFECT` | WordPress ISO-8601 timestamps (`2022-06-24T10:04:14+02:00`) matched 4-digit year patterns in `unverified_projs`. | Broken in Ops & Dev (`f405220`). | Stripped ISO-8601 CMS timestamps prior to project-date extraction in `sales_engine/research/company_research_service.py`. | `A36` | VERIFIED |
| `ST12-12` | Misleading financial eligibility | `CONFIRMED_DEFECT` | Preflight showed chunk-1 `Eligible` without distinguishing full-plan affordability vs next-attempt eligibility or displaying all 5 required estimates. | Broken in Ops & Dev (`f405220`). | Added 5-figure estimates & `classify_financial_eligibility` (`FULL_PLAN_AFFORDABLE`, `NEXT_ATTEMPT_ELIGIBLE` + `FULL_PLAN_NOT_AFFORDABLE`, `BLOCKED_BUDGET`, `BLOCKED_PROVIDER`, `UNKNOWN`) in `company_analysis_service.py`, `router.py`, and `company_research_review.html`. | `A50` | VERIFIED |
| `ST12-13` | Unsupported Priority C recommendation & negative BIM assertion | `CONFIRMED_DEFECT` | Local heuristic proposed Priority C ("does not exhibit BIM") overriding stored Priority B even when AI had not executed and `business_activities` was `Not Found`. | Broken in Ops & Dev (`f405220`). | Removed negative BIM claims from incomplete local evidence and preserved existing stored operator priority (`A`/`B`) when AI has not executed in `sales_engine/research/company_research_service.py`. | `A37`, `A38` | VERIFIED |
| `ST12-14` | Incorrect AI attribution (`AI Hypothesis` when AI never ran) | `CONFIRMED_DEFECT` | `company_research_review.html:1207` hardcoded `(AI Hypothesis — Pending Operator Verification)` regardless of `latest_successful_analysis`. | Broken in Ops & Dev (`f405220`). | Computed explicit `priority_provenance` (`OPERATOR_APPROVED`, `AI_GENERATED`, `LOCAL_HEURISTIC`) in `router.py` and rendered accurate labels in `company_research_review.html`. | `A37` | VERIFIED |
| `TI-01` | Stale active snapshot (`snap_a438704f1cc24fd8` 20p vs `snap_6dfbf1481c6c4adf` 30p) | `CONFIRMED_DEFECT` | Shared root cause with `ST12-01` (`_RESEARCH_SESSION_CACHE` stale pinning on `frontier_exhausted`). | Broken in Ops & Dev (`f405220`). | Shared fix with `ST12-01`. | `A03`, `A06` | VERIFIED |
| `TI-02` | Incomplete All Pages inventory (`20` instead of `30`) | `CONFIRMED_DEFECT` | Shared root cause with `ST12-01` (10 continuation pages including `/contatti` were in `snap_6dfbf1481c6c4adf` but hidden by stale cache). | Broken in Ops & Dev (`f405220`). | Shared fix with `ST12-01` & `ST12-04`. | `A03`, `A08` | VERIFIED |
| `TI-03` | Restricted manual selection pool | `CONFIRMED_DEFECT` | Shared root cause with `ST12-01` & `ST12-04`. | Broken in Ops & Dev (`f405220`). | Full 30-page inventory inspectable & manually selectable up to 20-page AI limit in `intelligent_page_selector.py` & `company_research_review.html`. | `A08`, `A11`, `A12` | VERIFIED |
| `TI-04` | Manual selection preservation across continuation | `NEW_REQUIREMENT` | Existing `research_page_selections` persisted only per single `snapshot_id` with no continuation remapping by stable URL/content hash or changed-evidence review gate. | Not implemented in Ops or Dev (`f405220`). | Added additive schema columns (`selection_revision`, `selected_page_identities_json`, `needs_review`, `review_reasons_json`, `remapped_from_snapshot_id`) and `remap_page_selection_for_continuation` in `research_store.py`, wired in `website_crawler.py`, gated in `company_analysis_service.py` & UI. | `A17`, `A18`, `A23` | VERIFIED |
| `TI-05` | Save Selection persistence & dispatch binding | `PARTIALLY_FIXED_IN_DEV` | Dev (`f405220`) persisted `research_page_selections`, but enforced `25` instead of `20`, lacked unsaved-changes dirty guard blocking dispatch, and `preview-estimate` ignored saved `MANUAL_OVERRIDE`. | Partial in Dev (`f405220`). | Enforced `20`-page cap in UI + backend (`router.py`, `intelligent_page_selector.py`, `company_analysis_service.py`), wired `preview-estimate` to saved `MANUAL_OVERRIDE`, added unsaved dirty guard disabling `#btnAnalyzeLLM` (`company_research_review.html`). | `A13`..`A16`, `A19`..`A25` | VERIFIED |
| `TI-06` | Duplicate supplementary recommendations (6 exact duplicates) | `CONFIRMED_DEFECT` | `recommend_supplementary_pages` excluded only `already_selected_ids`, recommending `www.`/`non-www.` and copy-pasted exact duplicates (`exfilanda`, `bartoli`, `poggi`, `progetti`, `civico24`). | Broken in Ops & Dev (`f405220`). | Excluded pages matching already-selected `evidence_id`, `body_content_sha256`/`content_sha256`, OR canonical `www.`/`non-www.` URL in `sales_engine/research/incremental_research.py`. | `A28`, `A29` | VERIFIED |
| `TI-07` | Potential false duplicate classification (`/progetti/exrud`, `exfilanda`, `exfp4`) | `EXPECTED_POLICY_BEHAVIOR` | Forensic DB inspection of `snap_6dfbf1481c6c4adf` confirmed `technoingegneria.it` published verbatim identical 1,087-char body text (`body_content_sha256=ecbe385d3161`, `"Complesso direzionale EX Rud - Lucca..."`) across all 3 URLs while differing only in `<title>` and raw HTML length (`29862`/`29992`/`29723`). Exact-duplicate content hashing is accurate; distinct project pages with distinct content remain non-duplicate. | Accurate content hashing in Ops & Dev. | Preserved distinct URL provenance & `duplicate_status`/`duplicate_of_url` visibility in `all_pages_inspector` (`intelligent_page_selector.py`) and verified distinct project preservation. | `A26`, `A27` | VERIFIED |
| `TI-08` | `/chi-siamo` (`Techno Ingegneria - Team`) classified as `SERVICES` | `CONFIRMED_DEFECT` | `"Ingegneria"` in `<title>Techno Ingegneria - Team</title>` gave `SERVICES` `+2.5`; `/chi-siamo` lacked explicit URL boost and `SERVICES` preceded `TEAM`/`ABOUT_COMPANY` in tie-breaker. | Broken in Ops & Dev (`f405220`). | Added brand-segment stripping, explicit URL-intent boosts for `ABOUT_COMPANY`/`TEAM`, reordered tie-breaker in `sales_engine/research/page_classifier.py`, and re-evaluated legacy conflicting `page_type` on existing snapshots in `intelligent_page_selector.py`. | `A31` | VERIFIED |
| `TI-09` | Inconsistent labels and field coverage | `CONFIRMED_DEFECT` | `missing_mandatory_categories` checked only primary categories while UI showed multi-labels on homepage (`ABOUT_COMPANY`, `CONTACT`), causing contradictory Missing Coverage warnings. | Broken in Ops & Dev (`f405220`). | Distinguished `missing_dedicated_categories` vs `missing_mandatory_categories` using both primary category and semantic labels in `sales_engine/research/intelligent_page_selector.py`. | `A32` | VERIFIED |
| `TI-10` | `Business Activities: Not Found` despite Structural/MEP/BIM/Revit evidence | `CONFIRMED_DEFECT` | `company_research_service.py` checked lowercase `"services"`/`"about"` against uppercase `page_type` (`"SERVICES"`, `"ABOUT_COMPANY"`) and split single-line `cleaned_text` only by `\n`. | Broken in Ops & Dev (`f405220`). | Made `page_type` matching case-insensitive (`services`, `about`, `about_company`, `bim_capabilities`, `home`) and added sentence-level extraction for single-line `cleaned_text` in `sales_engine/research/company_research_service.py`. | `A32`, `A37` | VERIFIED |
| `TI-11` | Inconsistent email noise warning on `Not Found` | `CONFIRMED_DEFECT` | Shared root cause with `ST12-10` (`is_malformed_contact_email("Not Found") == True`). | Broken in Ops & Dev (`f405220`). | Shared fix with `ST12-10` (`backend/sales_ui/router.py`). | `A35` | VERIFIED |
| `TI-12` | `EXTRACTED (Checksum/HQ Validated)` shown with `UNVERIFIED_PROJECT_LOCATION` | `CONFIRMED_DEFECT` | `company_research_review.html:1985` hardcoded combined provenance badge regardless of HQ verification status. | Broken in Ops & Dev (`f405220`). | Separated Snapshot Checksum, Extraction, and HQ Status badges driven by `hq_validation_status` / `hq_is_verified` in `backend/sales_ui/router.py` & `company_research_review.html`. | `A40` | VERIFIED |

---

## 3. DTA Studio Forensic Investigation & Exact Exposure Reconstruction

### Endpoint, Transport & HTTP 503 Origin (`DTA-01`)
- **Candidate / Cycle / Snapshot:** `cand:domain:dta-studio.it` / `cyc_19608bf9c213` / `snap_f6fb9a67d9744264`
- **Resolved Endpoint & Transport:** `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` via `openai_compatible` transport (`httpx.Client`, zero vendor SDK).
- **Same-Day Prior Baseline:** Three calls to the exact same endpoint and model (`gemini-3.5-flash-lite`) succeeded with HTTP 200 earlier on `2026-12-16` (`12:57:53`, `13:24:41`, `13:25:00` UTC).
- **Incident Window (`14:19:19`–`14:33:43` UTC):** All 11 physical dispatches received HTTP 503 (`TRANSIENT_PROVIDER_UNAVAILABLE`). The local adapter did not synthesize 503; exact upstream hop (Google backend vs intermediary edge) is **`UNKNOWN`** because raw HTTP response headers are not persisted. External provider availability is **not** claimed resolved by local code changes.

### Exact Per-Reservation Financial Reconstruction (`DTA-03`, `DTA-04`)
Read-only cross-reference of `research_attempt_reservations` (`research_cache.sqlite3`) and `llm_reservations` (`llm_usage.db`) — **11 reservations total, 1:1 paired, 0 duplicates, 0 orphans, 0 nested HTTP/SDK retries**:

| # | Logical Analysis | Commit ID | Attempt Key | RC Reservation ID | Global Reservation ID (`llm_usage.db`) | Est. In / Out Tokens | Reserved (µUSD) | Confirmed (µUSD) | Uncertain (µUSD) | State / Reason |
|---:|---|---|---|---|---|---:|---:|---:|---:|---|
| 1 | `an_7babbb3b3df1` | `rc_an_7babbb3b3df1` | `c1:a1` | `res_43b6eb1b3e6c43` | `res_7947cb5afdc1` | 2,928 / 2,500 | 7,129 | 0 | 7,129 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` (retry 2 blocked by `STANDARD` `$0.010`) |
| — | `an_98828a551631` | `rc_legacy_an_98828a551631` | — | *(none)* | *(none)* | — | 0 | 0 | 0 | `BLOCKED_GOVERNANCE` (cooldown active) |
| 2 | `an_9cd6339e322b` | `rc_an_9cd6339e322b` | `c1:a1` | `res_ef38d0ac4bea46` | `res_5dd20ec11fb7` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 3 | `an_9cd6339e322b` | `rc_an_9cd6339e322b` | `c1:a2` | `res_b5387188d8154b` | `res_5e0d72971751` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 4 | `an_9cd6339e322b` | `rc_an_9cd6339e322b` | `c1:a3` | `res_1adc604cd64a48` | `res_6d56e64c973c` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 5 | `an_9cd6339e322b` | `rc_an_9cd6339e322b` | `c1:a4` | `res_f85a55abfbe14d` | `res_ff34525e21ac` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 6 | `an_9cd6339e322b` | `rc_an_9cd6339e322b` | `c1:a5` | `res_565ee57af54a44` | `res_eba16b4aabe0` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` (`MAX_ATTEMPTS_EXHAUSTED`) |
| 7 | `an_8a55a9e38561` | `rc_an_8a55a9e38561` | `c1:a1` | `res_a34c181d370d4b` | `res_bbd97f08768e` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 8 | `an_8a55a9e38561` | `rc_an_8a55a9e38561` | `c1:a2` | `res_d8b77ee28d7b46` | `res_928be8328dd7` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 9 | `an_8a55a9e38561` | `rc_an_8a55a9e38561` | `c1:a3` | `res_2ced6b73c88b4e` | `res_ef5e8cdbe9a7` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 10 | `an_8a55a9e38561` | `rc_an_8a55a9e38561` | `c1:a4` | `res_1fe9b952212a4a` | `res_7675aec69007` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` |
| 11 | `an_8a55a9e38561` | `rc_an_8a55a9e38561` | `c1:a5` | `res_fea2ce90fc164a` | `res_065961a3c150` | 4,095 / 2,500 | 7,479 | 0 | 7,479 | `UNCERTAIN_USAGE` / `TRANSIENT_PROVIDER_UNAVAILABLE` (`MAX_ATTEMPTS_EXHAUSTED`) |

- **Prior observed uncertain exposure:** `7,129` µUSD (`$0.007129`)
- **Observed increase:** `10 × 7,479 = 74,790` µUSD (`$0.074790`) — exact match to the micro-USD
- **Final uncertain exposure:** `81,919` µUSD (`$0.081919`) | **Confirmed cost:** `$0.000000` | **Available budget:** `68,081` µUSD (`$0.068081`) | **Actual provider billing:** `UNKNOWN`

---

## 4. Repaired Architecture & System Contracts

### 4.1 Authoritative Cumulative Snapshot Contract
- `ResearchSnapshotStore.get_authoritative_active_snapshot(candidate_id, canonical_domain)` validates candidate identity, domain compatibility, `pages_succeeded > 0`, non-empty `content_checksum`, and cumulative lineage via `crawl_continuation_runs` (rejecting failed or 0-page snapshots rather than blindly trusting newest timestamp).
- Historical snapshots remain immutable; historical research commits continue resolving their original `snapshot_id`.
- `backend/sales_ui/router.py` resolves `get_authoritative_active_snapshot` first on `GET /research` and refreshes `_RESEARCH_SESSION_CACHE` before early returns on `frontier_exhausted` and `no_eligible_pending`.

### 4.2 Decoupled Evidence Inventory & Automatic/Manual Selection Contract
- **Crawl/Inventory vs AI Limits:** Retrieved page inventory (`All (N)`) is never truncated by the AI selection cap (`max_total_pages=20` initial, `20` supplementary, `40` combined distinct analyzed pages).
- **Automatic Selection:** Deterministically ranks the entire active snapshot inventory (not only the first 20 pages) and selects up to 20 usable, non-redundant pages.
- **Manual Selection & Save Contract:** Persists `candidate_id`, `snapshot_id`, `snapshot_checksum`, `selection_mode`, `selected_evidence_ids`, `selected_page_identities_json`, `content_fingerprints_json`, `selection_revision`, `needs_review`, and `review_reasons_json`. Enforces `<= 20` in both UI and backend. Unsaved UI edits trigger a visible dirty banner and disable `#btnAnalyzeLLM` until saved.
- **Continuation Preservation:** `remap_page_selection_for_continuation` remaps `MANUAL_OVERRIDE` selections across cumulative snapshots using stable URL identity + content hash, flagging `needs_review=True` and blocking AI dispatch when previously selected evidence is removed or materially changed.
- **Duplicate & Supplementary Handling:** Exact-duplicate pages remain inspectable with `duplicate_status` and `duplicate_of_url`; manual duplicate selections trigger a clear warning and deduplicate identical body text in the LLM prompt while preserving alias URL provenance; `recommend_supplementary_pages` excludes already-selected pages by `evidence_id`, content hash, and canonical `www.`/`non-www.` URL and marks `PROVISIONAL_RECOMMENDATIONS` vs `POST_ANALYSIS_RECOMMENDATIONS`.

### 4.3 Retry, Cooldown & Financial Safety Policy
- **Single Retry Layer:** `GeminiRetryPolicy.DEFAULT_MAX_ATTEMPTS = 2` (1 initial + at most 1 automatic retry for transient provider-unavailable errors) with bounded exponential backoff, jitter, and `Retry-After` honoring; `OpenAIProvider` explicitly configures `httpx.HTTPTransport(retries=0)` to prevent hidden transport retries.
- **Preserved Caps (Unchanged):** Global daily `$1.00`, global monthly `$15.00`, per-request `$0.10`; company tiers `STANDARD $0.010`, `EXTENDED $0.025`, `DEEP $0.050`, `ADVANCED_MULTI_AI $0.150`.
- **Cross-Database Atomicity Note:** Quota reservation (`research_cache.sqlite3`) and monetary reservation (`llm_usage.db`) reside in separate SQLite databases and are not jointly atomic in one DB transaction; partial failure compensates by releasing the prior reservation fail-closed with zero physical dispatch.
- **Preflight & Eligibility:** Exposes all 5 required estimates (`selected_evidence`, `next_attempt`, `full_plan`, `max_retry_exposure`, `remaining_company_budget`) and explicit eligibility states (`FULL_PLAN_AFFORDABLE`, `NEXT_ATTEMPT_ELIGIBLE` + `FULL_PLAN_NOT_AFFORDABLE`, `BLOCKED_BUDGET`, `BLOCKED_PROVIDER`, `UNKNOWN`).

---

## 5. Acceptance Scenarios Mapping (`A01`–`A55`)

All 55 acceptance scenarios are covered with deterministic offline verification in `tests/test_phase02_stab05b_r_stabilization.py` (plus existing STAB-02..STAB-05B suites):

| Scenarios | Primary Verification Test(s) |
|---|---|
| `A01`, `A02`, `A03`, `A04`, `A05`, `A06`, `A07` | `test_a01_to_a07_cumulative_snapshots_and_lineage`, `test_a06_a14_a15_a19_a40_a49_http_research_review_flow` |
| `A08`, `A09`, `A10`, `A11`, `A12` | `test_a08_to_a12_inventory_ranking_and_20_page_cap` |
| `A13`, `A14`, `A15`, `A16`, `A17`, `A18`, `A19`, `A20` | `test_a13_to_a20_manual_selection_persistence_and_continuation`, `test_a06_a14_a15_a19_a40_a49_http_research_review_flow` |
| `A21`, `A22`, `A23`, `A24`, `A25` | `test_a21_to_a25_dispatch_guards_and_exact_payload` |
| `A26`, `A27`, `A28`, `A29` | `test_a26_to_a29_duplicate_handling_and_supplementary_selection` |
| `A30`, `A31`, `A32`, `A33`, `A34`, `A35`, `A36`, `A37`, `A38` | `test_a30_invalid_template_url_rejection`, `test_a31_to_a38_classification_hq_email_dates_and_priority` |
| `A39`, `A40`, `A41`, `A42`, `A43`, `A44`, `A45`, `A46`, `A47`, `A48`, `A49`, `A50`, `A51`, `A52`, `A53` | `test_a39_to_a53_retry_financial_safety_cooldown_and_fail_closed`, `test_stab02_provider_governance.py`, `test_stab03_financial_governance.py` |
| `A54`, `A55` | `test_a54_and_a55_knowledge_email_and_four_db_recovery`, `test_stab04a..05b` |

---

## 6. Verification Results & Regression Triage

### 6.1 Focused & Database Contract Suites
- **STAB-02..STAB-05B-R + Crawl/Extraction/Commit Traceability Suite:** **54 passed, 0 failed**, 1 warning (`48.72s`)
- **Qualification, Outreach & Centralized DB Contract Suite:** **102 passed, 0 failed**, 1 warning (`13.66s`)
- **OP-05 JS Guard + STAB-05B-R Acceptance Verification (`test_company_research_review_js_02f04b.py` + `test_phase02_stab05b_r_stabilization.py`):** **10 passed, 0 failed**, 1 warning (`17.31s`)
- **Combined Focused Verification:** **158 distinct focused & DB contract tests passed, 0 failed**

### 6.2 Full Safe Offline Regression Suite & Differential Triage
Executed via `scripts/run_isolated_qa.py` across **260 test files** (excluding only `tests/test_website_analyzer_integration.py`, which requires live Ollama/internet/`requests` — exact same exclusion as `STAB-05B-R01`; zero new exclusions, zero `xfail`/`skip` additions):

| Metric | Operations Baseline (`f2afbd8`) | Prior Dev (`10ce031`) | Prior Dev (`f405220` / STAB-05B-R01) | STAB-05B-R Full Run | Post-OP05-Label-Fix Re-verify |
|---|---:|---:|---:|---:|---:|
| Collected | 2,518 | 2,543 | 2,544 | 2,552 | 2,552 |
| Passed | 2,098 | 2,088 | 2,094 | 2,101 | 2,102 |
| Failed | 385 | 421 | 416 | 417 | 416 |
| Skipped | 19 | 18 | 18 | 18 | 18 |
| Errors | 16 | 16 | 16 | 16 | 16 |
| Warnings | 78 | 78 | 78 | 78 | 78 |
| New Tests Passed | — | — | +1 | +8 (`A01`–`A55`) | +8 (`A01`–`A55`) |
| New Regressions vs `f405220` | — | — | 0 | 1 (`OP-05` label) | **0** |

**Differential Failure Classification (416 remaining failed + 16 remaining errors = 432 outcomes, identical to `STAB-05B-R01` `f405220`):**
- **Deployment-Critical Regressions:** **0**
- **Genuine New Regressions vs `f405220`:** **0** (the single label regression `test_company_research_review_js_02f04b::test_research_review_without_snapshot_guards_rr_refresh_preview_dom` caught in the full run was repaired by preserving `Advisory Full-Snapshot Est.:` and `Chunk-1 Preflight (Controls Admission):` alongside the 5-figure breakdown and re-verified `2/2` passing).
- **Pre-Existing / Legacy Expectation Clusters (432 total, unchanged from `STAB-05B-R01`):**
  - `LEGACY_EMAIL_OR_COMPOSER_EXPECTATION`: 90 (pre-STAB-04C prompt/composer/UI expectations)
  - `AUTH_OR_CSRF_FIXTURE`: 72 (pre-SEC-01 tests missing authenticated session/CSRF fixtures)
  - `DISCOVERY_OR_CRAWL_FIXTURE`: 63 (legacy discovery/enrichment/crawl fixtures)
  - `OTHER_LEGACY_FIXTURE`: 62 (legacy unit/acceptance fixtures predating Phase 2 stabilization)
  - `IMPLICIT_GEMINI_AUTH`: 50 (pre-STAB-02 tests omitting explicit `ProviderAccountStore` authorization — confirms STAB-02 fail-closed governance remains intact; 44 of the 46 delta vs `f2afbd8` are intentional STAB-02 fail-closed blocks)
  - `LEGACY_UI_OR_AUTH_FIXTURE`: 32 (pre-relocation UX/navigation tests)
  - `KNOWLEDGE_BASE_OR_PATH`: 25 (legacy KB/path expectations)
  - `HIST_ARCHIVE_FIXTURE_ERROR`: 16 (**16 setup errors**: 8 `FileNotFoundError` in `test_hist01/02/04` + 8 `PermissionError` in `test_hv02_2` writing under protected `src/data/staging/`)
  - `BROWSER_CACHE_BLOCKED`: 12 (Playwright tests intentionally blocked without `--allow-browser-cache`)
  - `LEGACY_QUALIFICATION_HANDOFF_EXPECTATION`: 8 (legacy AI Brief heading assertions)
  - `ENV_DEPENDENCY_MANIFEST`: 2 (`test_dependency_manifest_contract.py` expecting `requirements.txt` inside disposable `sqa_*` tree)

### 6.3 Real-Browser Playwright QA (`127.0.0.1:8001`)
- **Result:** **31 / 31 checks passed**, **0 console errors**, **0 page errors**, **0 unexpected HTTP errors**, **0 horizontal overflow** across `1440x900` and `1366x768` viewports.
- **Verified Flows:**
  - **Studio 12:** Frontier `62 usable / 0 remaining`, active 62-page snapshot, `All (62)`, auto cap `Selected (20)`, manual selection of page 21 (`/contatti/`) and page 50 (outside initial 20), unsaved-change alert before Save, `POST /selection` persistence across hard reload, updated preflight (`2 of 62 pages`), Torino HQ extracted cleanly with contaminated project address rejected, no false email noise warning, local heuristic provenance badge.
  - **Techno Ingegneria:** Frontier `30 usable / 0 remaining`, active 30-page snapshot, `All (30)`, duplicate badges inspectable, `/chi-siamo` classified `ABOUT_COMPANY`, supplementary marked `PROVISIONAL_RECOMMENDATIONS` with duplicates excluded, `business_activities` populated locally.
  - **dta studio:** Manual duplicate warning banner, mocked HTTP 503 dispatch capped at **2 physical attempts / 1 retry**, `0/40` analyzed counter on failed run, dynamic `$0.150` ceiling message, consistent Remaining Auth (`$0.136424`) in Research History.
- **Server Cleanup:** Isolated Development QA server on `127.0.0.1:8001` stopped cleanly after QA.

---

## 7. Remaining Limitations & Deployment Implications

1. **External Gemini Availability (`DTA-01`):** Upstream HTTP 503 errors on Google's `generativelanguage.googleapis.com` endpoint cannot be resolved by local application code; actual provider billing for historical post-dispatch 503 attempts remains `UNKNOWN` until reconciled against Google Cloud/AI Studio billing statements.
2. **Cross-Store Atomicity:** Quota (`research_cache.sqlite3`) and monetary (`llm_usage.db`) reservations remain separate SQLite databases with fail-closed compensation rather than a single cross-database ACID transaction.
3. **Existing Operations Historical Records:** Operations databases and historical research/financial records on port `8000` were strictly read-only and untouched; deploying these Development repairs to Operations requires separate owner authorization and standard pre-deployment backup/quiescence procedures.
