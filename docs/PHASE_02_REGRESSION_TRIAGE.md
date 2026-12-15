# PHASE-02-STAB-05B-R01: Differential Regression Triage & Deployment Gate

**Date:** 2026-12-15
**Development Branch:** `feature/sales-ai-intelligent-discovery-research`
**Evaluated Candidate (Before Repairs):** `10ce0318146690ade193a1bff3a2cdf50d76ba57`
**Protected Operations Baseline:** `f2afbd881fd3638d886124ed679cb6b8c9d04dcf` (port `8000`, untouched and running)

---

## 1. Differential Summary (Baseline vs Candidate-Before vs Candidate-After)

| Metric | Detached Baseline (`f2afbd8`) | Candidate-Before (`10ce031`) | Candidate-After (STAB-05B-R01) |
|---|---:|---:|---:|
| Collected | 2518 | 2543 | 2544 |
| Passed | 2098 | 2088 | 2094 |
| Failed | 385 | 421 | 416 |
| Skipped | 19 | 18 | 18 |
| Errors | 16 | 16 | 16 |
| Warnings | 78 | 78 | 78 |
| Excluded (`test_website_analyzer_integration.py`) | 1 file (1 test) | 1 file (1 test) | 1 file (1 test) |

Focused STAB-02..05B + repaired qualification/outreach suite: **57 passed, 0 failed, 1 warning in 28.98s**.

**Justification for Excluding `tests/test_website_analyzer_integration.py`:** Contains 1 `@pytest.mark.integration` test requiring live local Ollama (`127.0.0.1:11434`), live external `https://example.com`, and unpinned `requests` (absent from `.venv`). Equivalent safe offline coverage is provided by `tests/test_website_analyzer_unit.py`.

---

## 2. Differential Failure Classification (437 Candidate-Before Failed/Error Outcomes)

- **`PRE_EXISTING_FAILURE`:** **336** (same normalized failure/error signature as `f2afbd8`)
- **`CHANGED_FAILURE_SIGNATURE`:** **50** (failed in both baseline and candidate, e.g., now returning `BLOCKED_GOVERNANCE` instead of `BUDGET_EXCEEDED`/`FAILED` due to STAB-02 fail-closed default, or `sqa_*` temp path differences)
- **`NEW_REGRESSION`:** **51** (passed in `f2afbd8`, failed in `10ce031`):
  - **44** `IMPLICIT_GEMINI_AUTH` (legacy tests relying on the removed unsafe implicit Gemini `PAID_AUTHORIZED` fallback — proves STAB-02 fail-closed governance works)
  - **4** `LEGACY_EMAIL_OR_COMPOSER_EXPECTATION` (3 legacy AI Brief heading assertions; 1 `test_outreach::test_prompt_injection_isolation` asserting `"untrusted evidence only"`)
  - **3** `LEGACY_QUALIFICATION_HANDOFF_EXPECTATION` (`_FakeService` missing `.names` / `KnowledgeProvenanceEnvelope` missing `.source_version` in `company_qualification.py:400,407` — **real STAB-04B regression**)
- **`FIXED_IN_CANDIDATE`:** **15** (failed in baseline, passed in candidate)
- **`NEW_TEST_FAILURE`:** **0**

---

## 3. Root-Cause Clusters (437 Outcomes)

| Root-Cause Cluster | Count | Primary Cause |
|---|---:|---|
| `LEGACY_EMAIL_OR_COMPOSER_EXPECTATION` | 91 | Pre-STAB-04C prompt/composer/sender expectations & pre-relocation UI tests |
| `AUTH_OR_CSRF_FIXTURE` | 72 | Pre-SEC-01 tests missing authenticated session/CSRF fixtures |
| `DISCOVERY_OR_CRAWL_FIXTURE` | 63 | Legacy discovery/enrichment/extraction fixtures & offline crawl mocks |
| `OTHER_LEGACY_FIXTURE` | 62 | Legacy acceptance/unit fixtures predating Phase 2 stabilization |
| `IMPLICIT_GEMINI_AUTH` | 51 | Tests omitting explicit `ProviderAccountStore` Gemini authorization after STAB-02 |
| `LEGACY_UI_OR_AUTH_FIXTURE` | 32 | Legacy UX/UI tests (`test_ux*`, `test_navigation*`) |
| `KNOWLEDGE_BASE_OR_PATH` | 25 | Legacy KB/path fixtures & catalog expectations |
| `HIST_ARCHIVE_FIXTURE_ERROR` | 16 | **16 setup errors** (`8` `FileNotFoundError` in `test_hist01/02/04`; `8` `PermissionError` in `test_hv02_2` writing under protected `src/data/staging/`) |
| `BROWSER_CACHE_BLOCKED` | 12 | Playwright tests blocked by `run_isolated_qa.py` without `--allow-browser-cache` |
| `LEGACY_QUALIFICATION_HANDOFF_EXPECTATION` | 11 | Legacy qualification/handoff text & `_FakeService` compatibility |
| `ENV_DEPENDENCY_MANIFEST` | 2 | `test_dependency_manifest_contract.py` missing `requirements.txt` inside `sqa_*` temp copy |

---

## 4. Targeted Repairs & Safety Verifications

1. **`sales_engine/research/company_qualification.py` & `sales_engine/knowledge/context_coordinator.py`:** Fixed `AttributeError` on `.names` and `KnowledgeProvenanceEnvelope.source_version` (`getattr` fallback to `version_number`), restoring `test_company_qualification_02d02a.py` (2/2) and `_FakeService` compatibility.
2. **`sales_engine/outreach/email_prompt_builder.py`:** Restored `"untrusted evidence only"` alongside `"untrusted source data only"` inside `SECURITY & ISOLATION`, fixing `test_outreach.py` (25/25) while preserving `test_stab04c_email_alignment.py` (4/4).
3. **`tests/test_company_qualification_runtime_ui_02d02b.py`:** Seeded explicit synthetic Gemini authorization in `ProviderAccountStore` for `test_execute_company_analysis_triggers_qualification` (4/4).
4. **Email Accounting Verification (`_governed_generate`):**
   - Verified atomic quota slot reservation (`ProviderQuotaStore.reserve_quota_slot`) + atomic monetary reservation (`BudgetLedger.reserve(..., task_id="outreach_draft")`) + independent repair-retry authorization + `RECONCILED`/`UNCERTAIN` settlement.
   - **Cross-Store Atomicity Limitation:** `research_cache.sqlite3` (quota) and `llm_usage.db` (monetary) are separate SQLite databases; quota reservation occurs first, and if monetary reservation fails, `quota_store.release_quota_slot()` compensates immediately with **0 physical dispatches**. They are not jointly atomic under a single cross-database transaction.
5. **Backup Quiescence Verification (`coordinated_recovery.py`):**
   - Strengthened `VERIFIED_QUIESCENT` so a caller-supplied flag or incomplete dict is rejected (`ONLINE_BEST_EFFORT`). Requires `server_stopped=True`, `no_active_writers=True`, `process_check_passed=True`, non-empty `verified_by`, valid ISO-8601 `verified_at_utc`, AND a live `BEGIN IMMEDIATE` / `ROLLBACK` lock probe across all 4 SQLite DBs.
6. **True End-to-End Offline Transition Test (`test_stab05b_r01_true_end_to_end_workflow_transitions`):**
   - Verified application-level transitions: `LeadRegisterStore.save_record` -> `import_pybim_knowledge` -> `KnowledgeContextCoordinator` -> `EmailGenerator.generate_draft` (mocked authorized Gemini, atomic reservation & settlement) -> `ReviewStore.save_draft` (`pending_review`, `not_sent`) -> `create_coordinated_recovery_set` -> `verify_recovery_set` -> `restore_recovery_set`.

---

## 5. QA Artifact Paths

- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\baseline-results.xml`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\candidate-before-results.xml`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\candidate-after-results.xml`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\regression-delta.json`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\failure-clusters.json`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\failure-register.csv`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_r01_triage\deployment-gate.json`
- `C:\Users\hlotf\.gemini\antigravity\brain\2f7b6b5a-eecd-4d4a-beab-7acad1839b97\stab05b_browser_qa\qa_report.json` (21/21 checks, 10 screenshots)
