# Phase 2 Knowledge Base Foundation (STAB-04A)

**Date:** 2026-12-15
**Shared DB Path Resolver:** `resolve_knowledge_db_path()` (`sales_engine/knowledge/store.py`) -> `pybim_knowledge.sqlite3`

## 1. Authoritative Source Inventory

- **Catalog JSON:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input\pyBIM_Master_Service_Catalog_v2.5.json`
  - Schema: `pybim.service-catalog/2.5` (version `2.5`)
  - SHA256: `265705aac151954c1b8c7a33749377f9e816cbd6934c2d5bde92214cfa39a441`
  - Counts: `62` services (`34` `user_confirmed_ready`, `18` `catalogued_phase1`, `10` `user_confirmed_conditional`), `6` families, `3` cross-cutting packages.
- **Email Master Markdown:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input\pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md`
  - Version: `2.5`
  - SHA256: `e928e412ad9b63bcc00d54014e4880bac37bc0fe2407f65989815a7c65430ee9`

## 2. Database Path Resolution & Version Governance

- `resolve_knowledge_db_path()` checks `SALESAI_KNOWLEDGE_DB`, then `Path(SALES_OUTREACH_DB).parent / "pybim_knowledge.sqlite3"`, then `data/pybim_knowledge.sqlite3`. It rejects `sales_outreach.db` to prevent accidental fallback.
- `import_pybim_knowledge()` persists idempotently by `snapshot_checksum`, rolls back on validation failure, and fails closed on same-version checksum conflicts when `fail_on_same_version_conflict=True` (default in CLI).
- `GET /sales/admin/knowledge` uses `init_db=False` (zero writes/imports on GET) and displays `NOT IMPORTED` / `UNKNOWN` when empty.

## 3. Exact Manual Import Commands

Dry-run validation (zero DB writes):

```powershell
.\.venv_c4\Scripts\python.exe -m sales_engine.knowledge.importer --source "..\Sales-AI-Dev\Knowledge-Input\pyBIM_Master_Service_Catalog_v2.5.json" --email-master "..\Sales-AI-Dev\Knowledge-Input\pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md" --dry-run
```

Explicit manual import & initial baseline activation (when ready for operational deployment):

```powershell
.\.venv_c4\Scripts\python.exe -m sales_engine.knowledge.importer --source "..\Sales-AI-Dev\Knowledge-Input\pyBIM_Master_Service_Catalog_v2.5.json" --email-master "..\Sales-AI-Dev\Knowledge-Input\pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md" --activate --actor hamid
```

## 4. Backup Coverage & Remaining Consumer Gaps (STAB-04B Handoff)

- **Backup Gap:** `scripts/backup_manager.py` currently backs up only `sales_outreach.db` (NOT `pybim_knowledge.sqlite3`). Include `pybim_knowledge.sqlite3` in manual backup/coordinated recovery.
- **STAB-04B Gaps:** `router.py:8674` (`qualify_assess_candidate_action`) does not pass `knowledge_session`; `generate_ai_brief_text()`, `candidate_detail.html`, and `email_prompt_builder.py` do not yet consume `PybimKnowledgeStore` / `lookup_service_details()`.
