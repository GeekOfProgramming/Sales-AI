# Phase 2 Email Prompt Alignment & Commercial Claim Governance (STAB-04C)

**Date:** 2026-12-15
**Authoritative Email Master:** `Knowledge-Input/pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md`
**SHA256:** `e928e412ad9b63bcc00d54014e4880bac37bc0fe2407f65989815a7c65430ee9`

## 1. Three-Mode Definitions (Email Master v2.5)

- **MODE-A (External Delivery Partner):** Established organization; pyBIM (Padua, Italy) offers agreed technical BIM scope or selected work packages for their projects on a continuing project-by-project basis; no reciprocal project origin or referrals.
- **MODE-B (Reciprocal Collaboration):** Peer-level complementary firm; offers defined technical packages AND conditional two-way cooperation when suitable opportunities arise on either side, subject to scope, competence, and availability.
- **MODE-C (Combined Approach):** Uncertain/mixed structure; concrete external technical support first, then optional reciprocal cooperation; no implied knowledge of company size or purchasing model.

## 2. Owner Language Policy Overlay & Master Conflict

- **Conflict Documented:** Email Master v2.5 Section 13 specifies IT / DE (Germany/Austria/Switzerland) / EN.
- **Owner Operational Overlay (`LanguagePolicyOverlay` / `resolve_email_language`):**
  - Verified country == `Italy` -> `it`
  - Verified country != `Italy` (including Germany) -> `en`
  - Unknown country -> `en` fallback (preserving `UNKNOWN` country status)
  - Never infers country from domain suffix or website language; applies uniformly to subject, body, prompt instructions, and composer defaults.

## 3. Commercial Claim & Admission Governance

- Removed forced job/project-demand framing (`email_prompt_builder.py` & `mail_composer.html`).
- `EmailGenerator.generate_draft()` enforces fail-closed `evaluate_pre_dispatch_admission()` + `BudgetLedger` check before external provider dispatch (0 dispatches when unconfigured/disabled or budget exhausted; no automatic fallback).
- `GET /sales/mail-operations/compose` renders a deterministic local prompt preview with zero LLM dispatches, zero quota/budget reservations, and `EMAIL_SEND_ENABLED=false` preserved.

## 4. STAB-05 Handoff Items (Carry Forward)

A. Coordinated manual backup coverage for all four active databases.
B. Legacy `Knowledge-Input` test paths (`C:\Sales-AI-Dev\Knowledge-Input`).
C. Correct operational import paths.
D. Verified manual Knowledge Base import and activation procedure.
E. Research Commits traceability fixture after STAB-02.
F. Global and Discovery financial admission regression coverage.
G. Historical financial attribution and cross-ledger discrepancies.
H. Historical knowledge snapshot resolution and field precedence.
I. Integrated real-browser QA.
J. Audit of modified regression assertions and outstanding warnings.
K. Any remaining email generation provider-admission blocker (`SalesLLMClient` local Ollama vs external 6-provider selection).
