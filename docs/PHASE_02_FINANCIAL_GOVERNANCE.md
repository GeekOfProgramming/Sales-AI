# Phase 2 Financial Governance & Source-of-Truth Contract (STAB-03)

**Date:** 2026-12-15
**Shared Read Model:** `sales_engine/llm_gateway/financial_governance.py` (integer micro-USD, read-only `?mode=ro`, zero writes)
**Central UI Route:** `GET /sales/admin/financial-governance` (admin-only, read-only)

## 1. Financial Source-of-Truth Mapping

| Scope / Metric | Authoritative Store | Table(s) |
| :--- | :--- | :--- |
| Global ceilings (`$1.00/day`, `$15.00/mo`, `$0.10/req`) & global spend/exposure | `data/llm_usage.db` | `llm_reservations` |
| Company research cycles & attempt-level exposure (`STANDARD $0.010`..`ADVANCED_MULTI_AI $0.150`) | `data/research_snapshots/research_cache.sqlite3` | `research_budget_cycles`, `research_attempt_reservations` |
| Discovery run authorizations & exposure | `data/sales_outreach.db` | `discovery_ai_authorizations`, `discovery_ai_reservations` |
| Local provider quota window observations (1m/24h/30d) | `data/research_snapshots/research_cache.sqlite3` | `provider_quota_usage_events` |

## 2. Cross-Ledger Correlation & Double-Counting Prevention

- `research_attempt_reservations.global_reservation_id` and `discovery_ai_reservations.global_reservation_id` link attempt rows back to `llm_reservations.reservation_id`.
- `build_provider_financial_summary()` and `build_financial_governance_view()` treat `llm_reservations` as the authoritative global source and include only unlinked research/discovery rows whose `global_reservation_id` is absent from `llm_reservations`.
- **Read consistency limitation:** Because `llm_usage.db`, `research_cache.sqlite3`, and `sales_outreach.db` are independent SQLite files, read-only queries across them are point-in-time per file rather than a single cross-database atomic snapshot.

## 3. Settlement Status Semantics & Cost Separation

- **Global (`llm_reservations`):** `RESERVED` (active), `RECONCILED` (confirmed tokens & paid-eq `final_cost_usd`), `UNCERTAIN` (retains `final_cost_usd`/`reserved_usd`), `CANCELLED` (`0.0`).
- **Research (`research_attempt_reservations`):** `RESERVED` (active), `CONFIRMED` (paid-eq `confirmed_micro_usd`), `UNCERTAIN_USAGE` (retains `estimated_max_micro_usd`), `RELEASED` (`0` exposure).
- **Discovery (`discovery_ai_reservations`):** `RESERVED`, `CONFIRMED`, `UNCERTAIN`, `RELEASED`.
- **Actual billing limitation:** Confirmed token usage and `confirmed_micro_usd` represent local **paid-equivalent** calculations, NOT verified provider invoice billing. `actual_billed_usd` remains `UNKNOWN` unless `spend_provenance == 'ACTUAL_BILLED'` with verified `billable_cost_usd`.

## 4. Historical Attribution Gaps & Known Discrepancies

- Legacy or unlinked reservations without `provider_id`/`model` remain visible under `unattributed` rather than being dropped.
- Historical `cyc_6aecf10638f4` (`9751` micro-USD `UNCERTAIN_USAGE` for `cand:domain:tecnoengineering.com`) is preserved unchanged; `research_commits.py` (`P0-FIN-01`) and `build_admin_providers_view()` (`P0-FIN-02`) now both report `UNCERTAIN_USAGE` consistently with Durable Research Budget.
- Unavailable stores render `DATA UNAVAILABLE` / `UNKNOWN`, never `0.0`.

## 5. Manual Operator Inspection Workflow

1. Log in as an admin operator and open **Administration -> Financial Governance** (`/sales/admin/financial-governance`).
2. Inspect Overview caps/remaining daily & monthly budgets, Provider & Model attribution, Company Research Cycles, Discovery Runs, and paginated Attempt History.
3. Cross-check **Administration -> AI Providers & Models** (`/sales/admin/ai-providers`) for provider-level six-dimension usage.
