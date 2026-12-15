# Sales-AI Manual Operation Guide

**Workspace Root:** `C:\pyBIM Project Files\Sales-AI-Workspace`
**Operations Repo:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI`
**Development Repo:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\SalesAI`
**Launcher:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\Launcher`

> **Permanent Manual Execution Policy:** Windows Scheduled Tasks (`SalesAI-DailyBackup`, `pyBIM_SalesAI_MailboxSync`) are permanently retired and unregistered. All backups and mailbox syncs are invoked manually by the operator.

## 1. Starting and Stopping Sales-AI

- **Start via Control Center:** Double-click `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\Launcher\SalesAI-Control-Center.cmd` (or the Desktop shortcut `Sales-AI Control Center.lnk`).
  - Option `01`: Start server — All Providers (`Start-SalesAI.cmd`)
  - Option `02`: Start server — Brave + Gemini (`Start-SalesAI-Research.cmd`)
  - Option `05`: Open `http://127.0.0.1:8000/sales/login`
- **Stop cleanly:** Finish active work, then press `Ctrl+C` in the server console window (or use Option `03` guided stop in Control Center).

## 2. Manual Database Backup

Run from `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI`:

```powershell
.\.venv_c4\Scripts\python.exe scripts\backup_manager.py backup --mode manual
.\.venv_c4\Scripts\python.exe scripts\backup_manager.py list
.\.venv_c4\Scripts\python.exe scripts\backup_manager.py verify
```

## 3. Manual Mailbox Synchronization

- **Via UI:** Open Sales-AI at `http://127.0.0.1:8000/sales/login`, navigate to Mail Operations, and trigger manual sync.
- **Via CLI (offline status check):**

```powershell
Set-Location "C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI"
.\.venv_c4\Scripts\python.exe scripts\run_mailbox_pilot.py scheduler-status
```

## 4. Opening the Development Workspace

- **Main Dev Repo:** `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\SalesAI` (uses `.venv`)
- **Worktrees (repaired):**
  - `SalesAI-Combined-Release`
  - `SalesAI-Gemini-Cooldown-Hotfix`
  - `SalesAI-Gemini-Hotfix`
  - `SalesAI-Lifecycle-Hotfix`
  - `SalesAI-Outreach-Hotfix`

## 5. Managing Secure Provider Credentials

Credentials are stored in the Windows DPAPI vault (`%APPDATA%\pyBIM\SalesAI\api-secrets`). Run from `C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI`:

```powershell
.\scripts\SALESAI-SEVEN-PROVIDERS.ps1 -Mode StatusAll
.\scripts\SALESAI-SEVEN-PROVIDERS.ps1 -Mode SetupOne -Provider Brave
.\scripts\SALESAI-SEVEN-PROVIDERS.ps1 -Mode ProbeAll
```

## 6. Restoring from Verified Backups

1. Stop the Sales-AI server (`Ctrl+C`) and verify port `8000` is free.
2. Verify the target backup archive before restoring:

```powershell
Set-Location "C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI\SalesAI"
.\.venv_c4\Scripts\python.exe scripts\backup_manager.py verify --backup "<path-to-backup.db>"
.\.venv_c4\Scripts\python.exe scripts\backup_manager.py restore --backup "<path-to-backup.db>" --yes
```

3. For full workspace recovery, use the independent recovery checkpoint (`Sales-AI-Relocation-Backup_20261215_175611_UTC`) and `relocation_manifest.json`.
