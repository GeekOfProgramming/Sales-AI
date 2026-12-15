# Phase 3 Roadmap — Follow-up Outreach Management

- **Prerequisite Completed (`PHASE-02F-03C`):** Read-only Company & Email Finder (`/sales/finder`, `sales_engine/candidates/company_email_finder.py`) enables locating previously contacted companies by exact recipient email, RFC `Message-ID`, subject, contact name, canonical domain, or verified historical alias.

## Planned Phase 3 Capabilities
1. **Follow-up Leads Queue:** Dedicated queue of previously contacted companies (independent of `Ready to Email`), supporting first-contact and last-contact date filters plus confirmed outreach count filters.
2. **Configurable Follow-up Interval:** Operator-configurable minimum cooldown interval between confirmed outreach attempts.
3. **Reply & Suppression Gates:** Reuses alias-aware `SuppressionStore`, `ExcludedCompaniesStore`, and confirmed `mailbox_messages` / `historical_outreach_events` reply checks (`UNKNOWN` reply status never equated to no reply).
4. **Previous-Email Context & Draft Generation:** Surfaces prior confirmed email subject, recipient, timestamp, and thread context for follow-up draft generation.
5. **Register.it Draft Export & Sent Reconciliation:** Reuses existing Register.it Draft export, Sent Reconciliation, and duplicate follow-up prevention.
6. **Human-in-the-Loop Governance:** Retains strict manual operator approval and manual sending; **no automatic campaign sending or scheduling**.
