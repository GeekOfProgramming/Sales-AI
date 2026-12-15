# Project File Consolidation Proposal (WORKSPACE-RELOCATION-01)

> **Status:** Proposed only. No files outside the repositories were moved without explicit owner approval.

## Inventory Outside Repositories

1. **Desktop Shortcut:** `C:\Users\hlotf\Desktop\Sales-AI Control Center.lnk` (updated in place to point to `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\Launcher\SalesAI-Control-Center.cmd`).
2. **Independent Recovery Checkpoint:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Relocation-Backup_20261215_175611_UTC` (currently placed inside `Sales-AI-Workspace`; recommended to keep outside `Sales-AI-Workspace`, e.g. `C:\Sales-AI-Relocation-Backup_20261215_175611_UTC`, per backup isolation policy).
3. **Loose Root Files in `Sales-AI-Dev`:** `PROJECT_WALKTHROUGH_FA.md`, `Roadmap-LLMs.md`, `pilot-received.eml`, `SalesAI_export.zip`, `SalesAI_export.zip.sha256`, `send to github.txt`, `Roboto-Regular.ttf`.
4. **Sibling Project Folders in `C:\pyBIM Project Files`:** `Other Code Sources`, `Presentation - Preventivo - Signature`, `pyBIM-LLM`, `pyBIM-website` (separate projects; leave untouched).

## Proposed Placement (Pending Owner Approval)

| Target Folder (under `Sales-AI-Workspace`) | Proposed Items |
| :--- | :--- |
| `Documentation\` | `PROJECT_WALKTHROUGH_FA.md`, `Roadmap-LLMs.md`, `Sales-AI\Launcher\Commands.txt`, `Sales-AI\Launcher\SalesAI-Manual-FA.txt` (copies or links; keep Launcher copies if required by Control Center) |
| `QA-Reports\` | `pilot-received.eml`, historical QA exports/reports outside Git |
| `Tools\` | `SalesAI_export.zip`, `SalesAI_export.zip.sha256`, `send to github.txt`, `Roboto-Regular.ttf` |

## Invariants

- Keep all Git-managed files inside their respective repositories (`Sales-AI\SalesAI` and `Sales-AI-Dev\SalesAI`).
- Keep the independent recovery checkpoint outside the active workspace.
