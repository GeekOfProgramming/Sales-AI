# Phase 3 Requirement: AGENT-AUTOMATION-CONTROL

- **Requirement ID:** `AGENT-AUTOMATION-CONTROL`
- **Status:** Registered (Phase 3 Roadmap — **NOT implemented in `WORKSPACE-RELOCATION-01`**)
- **Default Policy:** `MANUAL` (Owner's permanent Manual Execution Policy)

## Covered Agents

Future centralized automation settings must govern:

1. **Mailbox Agent**
2. **Backup & Recovery Agent**
3. **Discovery Agent**
4. **Research Agent**
5. **Email Generation Agent**
6. **Follow-up Agent**

## Supported Execution Modes

- `MANUAL` (default)
- `SCHEDULED`
- `EVENT_DRIVEN`
- `DISABLED`

## Mandatory Governance & Safety Controls

- **Explicit Owner Authorization:** No agent may transition out of `MANUAL` or `DISABLED` without explicit owner authorization.
- **Task-Specific Permissions:** Scoped per agent and per operation.
- **Budget Limits:** Enforced ceiling per run/cycle before execution.
- **Audit History:** Immutable record of mode changes, authorizations, triggers, and outcomes.
- **Reliable Stop Controls:** Immediate operator kill/stop capability for any active run.
- **Outbound Email Restriction:** **No automatic outbound email sending** under any mode.
