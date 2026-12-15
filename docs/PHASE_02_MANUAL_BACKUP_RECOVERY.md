# Phase 2 Coordinated Manual Backup & Recovery (STAB-05A)

**Date:** 2026-12-15
**Engine:** `sales_engine/candidates/coordinated_recovery.py`
**CLI:** `scripts/backup_manager.py`

## 1. Authoritative 4-Database Inventory & Resolution

1. `sales_outreach.db` (`SALES_OUTREACH_DB` or `data/sales_outreach.db`)
2. `research_cache.sqlite3` (`SALESAI_RESEARCH_CACHE_DB` or `<sales_db_dir>/research_snapshots/research_cache.sqlite3`)
3. `llm_usage.db` (`SALESAI_LLM_USAGE_DB` or `<sales_db_dir>/llm_usage.db`)
4. `pybim_knowledge.sqlite3` (`resolve_knowledge_db_path(sales_db_path=...)`)

Missing sources are never created during backup; missing/empty required DBs yield `INCOMPLETE` (never `COMPLETE`).

## 2. Exact Verified Manual Commands

- **Coordinated 4-DB Manual Backup (Online):**
  `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py full-backup`
- **Coordinated 4-DB Manual Backup (Deployment-Grade Quiescent — only after stopping port 8000):**
  `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py full-backup --quiescent`
- **Verify Recovery Set:**
  `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py verify-set --set-dir "<path-to-recset>"`
- **Isolated Restore Rehearsal:**
  `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py restore-set --set-dir "<path-to-recset>" --dest "<isolated-dir>"`
- **List Recovery Sets & Legacy Partial Backups:**
  `.\.venv_c4\Scripts\python.exe scripts\backup_manager.py list-sets`

## 3. Consistency, Staging, Legacy & Security Rules

- **SQLite Backup Safety:** Uses `src_conn.backup(dst_conn)` over read-only URI connections (`?mode=ro`, `timeout=30.0`), preserving uncheckpointed WAL commits without mutating source DBs.
- **Cross-Database Consistency:** Online sets are explicitly classified `ONLINE_BEST_EFFORT`; deployment-grade `VERIFIED_QUIESCENT` requires stopping writers (`Ctrl+C` on port 8000) before running `full-backup --quiescent`.
- **Atomic Staging:** Staged in `.staging_<id>`; promoted to `recovery_sets/<id>` only when all 4 snapshots pass `PRAGMA integrity_check=ok` and `foreign_key_check=[]`. Failures leave `.incomplete_<id>` diagnostics without overwriting valid sets.
- **Legacy Compatibility:** Single-DB `*.db` backups remain accessible and labeled `LEGACY PARTIAL BACKUP`.
- **Sensitive-Data Handling:** Manifests (`manifest_schema_version="2.0"`) never include API keys, passwords, or tokens.
- **Operational Rollback:** Stop server (`Ctrl+C`), verify port `8000` is free, run `verify-set`, restore with explicit owner authorization, and restart via `Start-SalesAI.cmd`.
