# PHASE-02-STAB-05B: Integrated QA, Security & Financial Safety, Real-Browser Verification, and STAB-05C Deployment Readiness Gate

**Date:** 2026-12-15
**Development Branch:** `feature/sales-ai-intelligent-discovery-research`
**Protected Operations Baseline:** `f2afbd881fd3638d886124ed679cb6b8c9d04dcf` (port `8000`, untouched and running)
**Retired Scheduled Tasks:** `SalesAI-DailyBackup`, `pyBIM_SalesAI_MailboxSync` (verified absent)

---

## 1. Consolidated Stabilization Defect Register

| ID | Original Defect | Fix Commit / Mission | Key Files | Regression Test | Status |
|---|---|---|---|---|---|
| **P0-FIN-01** | `research_commits.py` checked `UNCERTAIN` instead of `UNCERTAIN_USAGE` | `5b121a7` (STAB-03) | `sales_engine/research/research_commits.py` | `tests/test_stab03_financial_governance.py` | **VERIFIED** |
| **P0-FIN-02** | `provider_governance.py` hardcoded `active_reserved_usd=0.0`, `uncertain_exposure_usd=0.0` | `5b121a7` (STAB-03) | `sales_engine/llm_gateway/provider_governance.py`, `financial_governance.py` | `tests/test_stab03_financial_governance.py` | **VERIFIED** |
| **P1-PROV-01** | Implicit Gemini `PAID_AUTHORIZED` fallback when `provider_account_configs` empty; draft UI bound to active `p` | `318d0c9` (STAB-02) | `provider_governance.py`, `admin_ai_providers.html` | `tests/test_stab02_provider_governance.py` | **VERIFIED** |
| **P1-KB-01** | Knowledge importer defaulted to `sales_outreach.db` while readers used `pybim_knowledge.sqlite3` | `70f7032` (STAB-04A) | `sales_engine/knowledge/store.py`, `importer.py` | `tests/test_stab04a_knowledge_foundation.py` | **VERIFIED** |
| **P1-HANDOFF-01** | `qualify_assess_candidate_action` omitted `knowledge_session`; AI Brief built before `qual_assessment`; `BIMMaturity.unknown`; header ignored `Firenze, Italy` | `0427ae5` (STAB-04B) | `backend/sales_ui/router.py`, `candidate_detail.html` | `tests/test_stab04b_qualification_handoff.py` | **VERIFIED** |
| **P1-EMAIL-01** | Forced demand framing, German defaults, missing admission/atomic reservation in `EmailGenerator` | `8e537e7` (STAB-04C) + STAB-05B commit | `sales_engine/outreach/email_generator.py`, `email_prompt_builder.py` | `tests/test_stab04c_email_alignment.py`, `tests/test_stab05b_integrated_safety.py` | **VERIFIED** |
| **P2-UI-01** | `$None/1M out` rendering for missing output pricing | `318d0c9` (STAB-02) | `admin_ai_providers.html` | `tests/test_stab02_provider_governance.py` | **VERIFIED** |
| **STAB-05A-REC** | Single-DB backup only; no 4-DB manifest/restore; quiescence flag unchecked | `1b9e081` (STAB-05A) + STAB-05B commit | `sales_engine/candidates/coordinated_recovery.py`, `scripts/backup_manager.py` | `tests/test_stab05a_manual_recovery.py`, `tests/test_stab05b_integrated_safety.py` | **VERIFIED** |

---

## 2. Regression Assertion Audit & Warning Investigation

- **Assertion Audit:** Audited test updates across STAB-02 through STAB-05B. All updates in STAB-05B were **fixture/signature corrections** (portable `Knowledge-Input` path resolution in `test_pybim_knowledge_*.py`, explicit synthetic `ProviderAccountStore.save_config(...)` in `test_pybim_knowledge_consumers.py` and `test_research_commits_traceability_02e.py`, and `SALESAI_BUDGET_ENABLED=true` in `test_stab04c_email_alignment.py` so `BudgetPolicyConfig.from_env()` remains fail-closed under `conftest.py`'s `false` default). Zero safety assertions were weakened or removed.
- **Recurring Warning Source:**
  - `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.` from `tests/support/authenticated_client.py:28` (`from starlette.testclient import TestClient` with pinned `httpx`). Non-blocking; no dependency upgrade performed per policy.
  - `PytestUnknownMarkWarning: Unknown pytest.mark.asyncio` in legacy async tests (`pytest-asyncio` not registered in `pytest.ini`).

---

## 3. Integrated Offline Regression Results (`scripts/run_isolated_qa.py`)

1. **Focused Stabilization + Legacy KB/Research Suite (13 files):**
   - Command: `.\.venv\Scripts\python.exe scripts/run_isolated_qa.py tests/test_stab02_provider_governance.py tests/test_stab03_financial_governance.py tests/test_stab04a_knowledge_foundation.py tests/test_stab04b_qualification_handoff.py tests/test_stab04c_email_alignment.py tests/test_stab05a_manual_recovery.py tests/test_stab05b_integrated_safety.py tests/test_pybim_knowledge_foundation.py tests/test_pybim_knowledge_consumers.py tests/test_pybim_knowledge_sync.py tests/test_pybim_knowledge_versioning.py tests/test_pybim_multilingual_vocabulary.py tests/test_research_commits_traceability_02e.py`
   - Result: **52 passed, 0 failed, 1 warning in 29.40s**.
2. **Centralized DB Contract Suite (3 files, verified in STAB-05A):**
   - **38 passed, 0 failed** (`test_centralized_db_activation_contract.py`, `test_cli_db_runtime_composition.py`, `test_remaining_centralized_db_consumers.py`).
3. **Full Safe Offline Suite (`tests/test_*.py` excluding `test_website_analyzer_integration.py` which requires unpinned `requests`):**
   - Collected: **2543** | Passed: **2088** | Failed: **421** | Skipped: **18** | Errors: **16** | Warnings: **78** | Duration: **743.76s (12m23s)**.
   - Legacy failures are concentrated in pre-STAB-02 UI/Playwright tests (browser cache disabled by `run_isolated_qa.py`), legacy Gemini tests expecting implicit `PAID_AUTHORIZED` fallback, and pre-STAB-04B/C prompt/UI text assertions.

---

## 4. Email Atomic Financial Accounting & Prompt/Knowledge Safety

- `EmailGenerator._governed_generate()` (`sales_engine/outreach/email_generator.py`) now enforces for all remote providers (`eff_pid != "ollama"`):
  1. `evaluate_pre_dispatch_admission(...)`
  2. `ProviderQuotaStore.reserve_quota_slot(..., require_known_limits=True)`
  3. `BudgetLedger.reserve(..., task_id="outreach_draft")` (releases quota slot if reservation fails; **0 physical dispatches**)
  4. `reconcile_response(...)` on success (retains `UNCERTAIN` via `LLMUncertainUsageError` if token usage missing)
  5. `mark_reservation_failed(..., dispatched=True)` on timeout/exception (retains `UNCERTAIN` exposure)
  6. Independent authorization + reservation for the single JSON repair retry.
- `coordinated_recovery.py`: `VERIFIED_QUIESCENT` now requires explicit `quiescence_evidence` (`server_stopped=True`, `no_active_writers=True`, `verified_by`, `verified_at_utc`); an unverified `quiescence_verified=True` flag falls back to `ONLINE_BEST_EFFORT`.

---

## 5. Real-Browser QA (`127.0.0.1:8001` Isolated Server)

- **Viewports:** `1440x900` and `1366x768` (Playwright Chromium headless, synthetic DBs, `EMAIL_SEND_ENABLED=false`, `OUTBOUND_SEND_ENABLED=false`, `PILOT_ALLOW_LIVE_SEND=false`, no real provider keys).
- **Routes Verified (HTTP 200, 0 horizontal overflow, 0 console errors, 0 page errors, 0 HTTP >= 400):**
  - `/sales/login`, `/sales/dashboard`, `/sales/admin/ai-providers`, `/sales/admin/financial-governance`, `/sales/admin/knowledge`, `/sales/candidates/cand:domain:tecnoengineering.com`, `/sales/candidates/cand:domain:tecnoengineering.com/research`, `/sales/mail-operations/compose?candidate_id=cand:domain:tecnoengineering.com`, `/sales/discovery`, `/sales/finder`.
- **Content & Recovery Checks:** `knowledge_counts_visible=true` (62 services, v2.5), `financial_9751_visible=true` (`$0.009751` / `9751`), `candidate_firenze_visible=true` (`Firenze, Italy`, no `BIMMaturity.unknown`), followed by `create_coordinated_recovery_set` (`COMPLETE`), `verify_recovery_set` (`success=true`), and isolated `restore_recovery_set` (`success=true`).
- **QA Artifacts:** `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_browser_qa\` (`qa_report.json` + 10 PNG screenshots).

---

## 6. Control Center Patch for STAB-05C

Update `Sales-AI\Launcher\SalesAI-Control-Center.ps1` `Show-Backup` (preserve menu numbering `10`):
- Replace `scripts\backup_manager.py backup --mode manual` instruction with:
  - Full 4-DB recovery set: `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py full-backup --mode manual`
  - List sets: `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py list-sets`
  - Verify set: `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py verify-set --set-dir "<path>"`
  - Isolated restore validation: `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py restore-set --set-dir "<path>" --dest-dir "<isolated_temp_dir>"`

---

## 7. STAB-05C Deployment Readiness Package

1. **Protected Operations Baseline:** `f2afbd881fd3638d886124ed679cb6b8c9d04dcf` (`C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI`).
2. **Maintenance Window & Write Quiescence:** Stop Operations server on `127.0.0.1:8000`; confirm no Python/Uvicorn/CLI writers hold SQLite locks; record `quiescence_evidence` (`server_stopped=true`, `no_active_writers=true`, operator, UTC timestamp).
3. **Pre-Deployment Recovery Set & Rehearsal:**
   - Run `full-backup --mode manual --quiescence-verified` (with evidence) to create a `COMPLETE` 4-DB recovery set.
   - Run `verify-set --set-dir "<recset_dir>"` and isolated `restore-set` into a temporary directory.
4. **Code Promotion:** Fast-forward-only `git pull --ff-only` / `git merge --ff-only` of verified Dev commit into Operations; verify `git rev-parse HEAD` parity.
5. **Knowledge Source Validation, Import & Activation (Operations):**
   - Verify SHA256s: `pyBIM_Master_Service_Catalog_v2.5.json` (`265705aac151954c1b8c7a33749377f9e816cbd6934c2d5bde92214cfa39a441`), `pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md` (`e928e412ad9b63bcc00d54014e4880bac37bc0fe2407f65989815a7c65430ee9`).
   - Run manual import + activation against centralized `pybim_knowledge.sqlite3` (62 services, 6 families, 3 packages; 34 ready, 18 catalogued, 10 conditional).
6. **Control Center Update & Startup:** Apply the `Show-Backup` update in `SalesAI-Control-Center.ps1`; start Operations on `127.0.0.1:8000` (1 worker) with `SALESAI_BUDGET_ENABLED=true`, `OUTBOUND_SEND_ENABLED=false`, `EMAIL_SEND_ENABLED=false`, `PILOT_ALLOW_LIVE_SEND=false`, DPAPI loader.
7. **Post-Deployment Checks & Rollback:** Verify `/sales/admin/ai-providers` (fail-closed until STAB-06A/B), `/sales/admin/financial-governance` (`$0.009751` preserved), `/sales/admin/knowledge` (v2.5 active), EN3/Energek/Tecnoengineering read-only routes. Rollback trigger: any DB integrity failure, missing protected rows, or route 500; rollback via `restore-set` + `git checkout` to `f2afbd881fd3638d886124ed679cb6b8c9d04dcf`.

**Deferred to STAB-06A/B (Not Completed Here):** External provider account dashboard verification and bounded live LLM output validation.

**GATE DECISION:** **READY FOR OWNER DEPLOYMENT REVIEW** (see [PHASE_02_REGRESSION_TRIAGE.md](PHASE_02_REGRESSION_TRIAGE.md) for full differential failure classification of all 437 pre-existing/obsolete/fixture outcomes and targeted STAB-05B-R01 repairs).
