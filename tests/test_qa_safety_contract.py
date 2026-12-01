"""
tests/test_qa_safety_contract.py
QA-01A focused regression tests proving isolated QA runner safety, pre-collection
database protection, operational-DB non-access, environment scrubbing, controlled
plugin loading, child-process isolation, and runner-owned cleanup.

All tests use synthetic temporary directories and synthetic protected roots only.
Never accesses C:/Sales-AI/SalesAI, real credentials, DPAPI, or live providers.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import warnings

import pytest

from scripts import run_isolated_qa as qa_runner
from tests.support.isolated_subprocess import (
    QA_ISOLATION_MARKER_ENV,
    QA_PROTECTED_ROOTS_ENV,
    _REPO_ROOT,
    build_scrubbed_qa_env,
    install_sqlite_connection_guard,
    is_path_prohibited_for_qa,
    parse_sqlite_target_path,
    run_isolated_subprocess,
    uninstall_sqlite_connection_guard,
)


def _create_synthetic_repo(tmp_path: Path) -> Path:
    """Create a minimal synthetic repository tree containing fake operational files to exclude."""
    fake_repo = tmp_path / "fake_dev_repo"
    (fake_repo / "tests" / "support").mkdir(parents=True)
    (fake_repo / "sales_engine").mkdir(parents=True)
    (fake_repo / "backend").mkdir(parents=True)
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "config").mkdir(parents=True)
    (fake_repo / "data" / "backups").mkdir(parents=True)
    (fake_repo / ".git").mkdir(parents=True)
    (fake_repo / ".venv").mkdir(parents=True)

    # Copy real tests/support/isolated_subprocess.py and tests/conftest.py into synthetic repo
    (fake_repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (fake_repo / "tests" / "support" / "__init__.py").write_text("", encoding="utf-8")
    (fake_repo / "tests" / "support" / "isolated_subprocess.py").write_text(
        (_REPO_ROOT / "tests" / "support" / "isolated_subprocess.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (fake_repo / "tests" / "conftest.py").write_text(
        (_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (fake_repo / "pytest.ini").write_text(
        (_REPO_ROOT / "pytest.ini").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # Plant synthetic operational / sensitive files that MUST NEVER be copied
    (fake_repo / ".env").write_text("GEMINI_API_KEY=DO_NOT_COPY\n", encoding="utf-8")
    (fake_repo / ".env.local").write_text("SMTP_PASSWORD=DO_NOT_COPY\n", encoding="utf-8")
    (fake_repo / "data" / "sales_outreach.db").write_bytes(b"FAKE_OP_DB")
    (fake_repo / "data" / "sales_outreach.db-wal").write_bytes(b"FAKE_WAL")
    (fake_repo / "data" / "backups" / "auto_backup.db").write_bytes(b"FAKE_BACKUP")
    (fake_repo / "data" / ".mailbox_credentials.enc").write_bytes(b"FAKE_DPAPI")
    (fake_repo / "config" / "secret_copy.db").write_bytes(b"NESTED_DB")
    (fake_repo / "config" / "safe_setting.json").write_text('{"ok": true}\n', encoding="utf-8")
    (fake_repo / ".git" / "HEAD").write_text("ref: refs/heads/fake\n", encoding="utf-8")
    (fake_repo / ".venv" / "marker.txt").write_text("venv", encoding="utf-8")
    return fake_repo


# =============================================================================
# 1. Operational DB Non-Access in tests/conftest.py
# =============================================================================


def test_conftest_never_opens_or_hashes_operational_database() -> None:
    """tests/conftest.py removes all operational DB reading, dumping, and hashing logic."""
    conftest_src = (_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "_compute_db_dump_hash" not in conftest_src
    assert "iterdump" not in conftest_src
    assert "conn.backup(" not in conftest_src
    assert "pytest_configure" in conftest_src
    assert "install_sqlite_connection_guard" in conftest_src


# =============================================================================
# 2. Dev Interpreter Selection, Target Selection & Source-Only Copy Safety
# =============================================================================


def test_interpreter_selection_and_target_validation_fail_closed(tmp_path: Path) -> None:
    """Runner resolves dev .venv interpreter, requires explicit tests/ targets, and rejects unsafe paths."""
    # 1. Synthetic dev repo with .venv interpreter resolves cleanly
    fake_dev = tmp_path / "dev_checkout"
    fake_py = (
        fake_dev / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else fake_dev / ".venv" / "bin" / "python"
    )
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("", encoding="utf-8")
    resolved_py = qa_runner.resolve_dev_python_interpreter(repo_root=fake_dev)
    assert resolved_py == fake_py.resolve()

    # 2. Explicit valid override (current dev interpreter) accepted; operational checkout rejected
    assert qa_runner.resolve_dev_python_interpreter(override=Path(sys.executable)).is_file()
    if os.name == "nt":
        with pytest.raises(PermissionError, match="protected operational checkout"):
            qa_runner.resolve_dev_python_interpreter(
                override=Path("C:/Sales-AI/SalesAI/.venv/Scripts/python.exe")
            )

    # Rejects relative override
    with pytest.raises(ValueError):
        qa_runner.resolve_dev_python_interpreter(override=Path("python.exe"))

    # Rejects empty target list (no unrestricted discovery)
    with pytest.raises(ValueError, match="At least one explicit"):
        qa_runner.validate_selected_test_targets([], source_root=_REPO_ROOT)

    # Rejects traversal, absolute paths, non-tests paths, and option strings
    for bad in (
        "../outside.py",
        "tests/../scripts/backup_manager.py",
        "scripts/backup_manager.py",
        str(_REPO_ROOT / "tests" / "test_qa_safety_contract.py"),
        "-k",
        "",
        "tests/bad\x00.py",
    ):
        with pytest.raises(ValueError):
            qa_runner.validate_selected_test_targets([bad], source_root=_REPO_ROOT)

    # Rejects unreviewed plugin
    with pytest.raises(ValueError, match="Unreviewed pytest plugin"):
        qa_runner.run_isolated_qa(
            ["tests/test_db_runtime_contract.py"],
            python_exe=Path(sys.executable),
            plugins=["unapproved_plugin_xyz"],
            temp_base=tmp_path,
        )


def test_disposable_tree_excludes_operational_files_and_rejects_symlinks(tmp_path: Path) -> None:
    """Disposable source-only copy excludes .env/data/.git/.venv/*.db and rejects symlink/junction traps."""
    fake_repo = _create_synthetic_repo(tmp_path)
    dest_tree = tmp_path / "copied_tree"

    qa_runner.build_disposable_source_tree(fake_repo, dest_tree, include_conftest=True)

    # Allowed files copied
    assert (dest_tree / "tests" / "conftest.py").is_file()
    assert (dest_tree / "config" / "safe_setting.json").is_file()
    assert (dest_tree / "pytest.ini").is_file()

    # Excluded operational / sensitive files NEVER copied
    assert not (dest_tree / ".env").exists()
    assert not (dest_tree / ".env.local").exists()
    assert not (dest_tree / "data").exists()
    assert not (dest_tree / ".git").exists()
    assert not (dest_tree / ".venv").exists()
    assert not (dest_tree / "config" / "secret_copy.db").exists()

    # Symlink / NTFS junction trap inside source tree fails closed
    external_secret = tmp_path / "external_protected_secret"
    external_secret.mkdir()
    (external_secret / "secret.txt").write_text("SECRET", encoding="utf-8")
    link_path = fake_repo / "config" / "evil_link"
    created_link = False
    try:
        os.symlink(external_secret, link_path, target_is_directory=True)
        created_link = True
    except OSError:
        # Windows without developer-mode symlink privileges: create NTFS directory junction
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(external_secret)],
                capture_output=True,
                text=True,
            )
            created_link = res.returncode == 0

    if created_link:
        try:
            with pytest.raises(PermissionError, match="symlink or junction"):
                qa_runner.build_disposable_source_tree(fake_repo, tmp_path / "copied_tree_2")
        finally:
            if link_path.exists() or os.path.islink(link_path):
                if os.name == "nt":
                    subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)
                else:
                    link_path.unlink()


# =============================================================================
# 3. SQLite Connection Guard (Paths, URIs, Sidecars, Case, Symlinks, :memory:)
# =============================================================================


def test_sqlite_guard_blocks_protected_paths_uris_sidecars_and_allows_memory(tmp_path: Path) -> None:
    """In-process sqlite3.connect guard blocks protected synthetic roots including ?mode=ro URIs."""
    synthetic_op_data = (tmp_path / "Synthetic-Sales-AI" / "SalesAI" / "data").resolve()
    synthetic_op_data.mkdir(parents=True)
    op_db = synthetic_op_data / "sales_outreach.db"
    safe_db = (tmp_path / "allowed_temp" / "ok.db").resolve()
    safe_db.parent.mkdir(parents=True)

    install_sqlite_connection_guard(protected_roots=[synthetic_op_data])
    try:
        # 1. Direct, relative traversal, sidecar, backup, and Windows case targets blocked BEFORE open
        blocked_targets = [
            str(op_db),
            str(synthetic_op_data / "sales_outreach.db-wal"),
            str(synthetic_op_data / "backups" / ".." / "sales_outreach.db"),
            str(synthetic_op_data / "backups" / "auto_backup.db"),
        ]
        if os.name == "nt":
            blocked_targets.append(str(op_db).upper())

        for target in blocked_targets:
            with pytest.raises(PermissionError, match="CRITICAL QA ISOLATION GUARD"):
                sqlite3.connect(target)

        # 2. Read-only SQLite URI, mode=memory evasion URI, percent-encoded URI, and sqlite3.dbapi2 blocked
        ro_uri = f"{op_db.as_uri()}?mode=ro"
        with pytest.raises(PermissionError, match="CRITICAL QA ISOLATION GUARD"):
            sqlite3.connect(ro_uri, uri=True)

        mem_evasion_uri = f"{op_db.as_uri()}?mode=memory"
        with pytest.raises(PermissionError, match="CRITICAL QA ISOLATION GUARD"):
            sqlite3.connect(mem_evasion_uri, uri=True)

        with pytest.raises(PermissionError, match="CRITICAL QA ISOLATION GUARD"):
            sqlite3.dbapi2.connect(str(op_db))

        # 3. Non-existent protected DB was NEVER created on disk
        assert not op_db.exists()

        # 4. In-memory DB and approved temp DB succeed cleanly
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.execute("SELECT 1").fetchone()
        mem_conn.close()

        ok_conn = sqlite3.connect(str(safe_db))
        ok_conn.execute("CREATE TABLE t (x INT)")
        ok_conn.close()
        assert safe_db.is_file()

        # 5. Parse helper handles UNC rejection and URI decoding accurately
        unc_reason = is_path_prohibited_for_qa(
            Path(r"\\server\share\sales.db"),
            protected_roots=[synthetic_op_data],
        )
        assert unc_reason is not None
        assert parse_sqlite_target_path(":memory:") is None
        assert parse_sqlite_target_path("file::memory:?cache=shared", uri=True) is None
        assert parse_sqlite_target_path("file:?mode=memory", uri=True) is None
        parsed_uri = parse_sqlite_target_path(ro_uri, uri=True)
        assert parsed_uri == op_db
    finally:
        uninstall_sqlite_connection_guard()


# =============================================================================
# 4. Pre-Collection Probe, Env Scrubbing, Plugins, Warnings, Exit Codes & Cleanup
# =============================================================================


def test_pre_collection_direct_pytest_blocked_before_module_import(tmp_path: Path) -> None:
    """Direct unisolated pytest fails in pytest_configure BEFORE importing or collecting test modules."""
    fake_repo = _create_synthetic_repo(tmp_path)
    sentinel_file = tmp_path / "collection_ran_sentinel.txt"
    probe_test = fake_repo / "tests" / "test_probe_unisolated.py"
    probe_test.write_text(
        f"from pathlib import Path\n"
        f"Path({str(sentinel_file)!r}).write_text('IMPORTED', encoding='utf-8')\n"
        f"def test_never_collected():\n"
        f"    assert True\n",
        encoding="utf-8",
    )

    # Launch bare pytest WITHOUT isolated DB env overrides
    bare_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        not in {
            "SALES_OUTREACH_DB",
            "SALESAI_DB_PATH",
            "SALESAI_CANDIDATES_DB",
            QA_ISOLATION_MARKER_ENV.upper(),
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
        }
    }
    bare_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    bare_env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "tests/test_probe_unisolated.py",
        ],
        cwd=str(fake_repo),
        env=bare_env,
        capture_output=True,
        text=True,
    )
    # Pytest UsageError exits with code 4 (non-zero) BEFORE collecting or importing the module
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "CRITICAL QA SAFETY GUARD" in combined
    assert not sentinel_file.exists(), "Test module must NOT be imported before pre-collection guard"


def test_pre_collection_sqlite_guard_blocks_import_time_protected_db_open(tmp_path: Path) -> None:
    """Harmless synthetic collection-time probe: import-time sqlite3.connect to protected DB fails closed."""
    fake_repo = _create_synthetic_repo(tmp_path)
    synthetic_protected = (tmp_path / "protected_collection_root").resolve()
    synthetic_protected.mkdir()
    forbidden_db = synthetic_protected / "sales_outreach.db"

    probe_test = fake_repo / "tests" / "test_collection_time_db_probe.py"
    probe_test.write_text(
        "import sqlite3\n"
        f"sqlite3.connect({str(forbidden_db)!r})\n"
        "def test_unreachable():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    temp_base = tmp_path / "runner_temp"
    temp_base.mkdir()
    res = qa_runner.run_isolated_qa(
        ["tests/test_collection_time_db_probe.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        extra_protected_roots=[synthetic_protected],
        capture_output=True,
    )
    assert res.returncode != 0
    combined = res.stdout + res.stderr
    assert "CRITICAL QA ISOLATION GUARD" in combined
    assert not forbidden_db.exists(), "Pre-collection guard must block before creating DB file"


def test_runner_env_scrubbing_plugins_warnings_exit_codes_and_safe_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runner scrubs secrets/APPDATA, disables plugin autoload, preserves warnings/exit codes, cleans only own dir."""
    fake_repo = _create_synthetic_repo(tmp_path)
    temp_base = tmp_path / "qa_temp_base"
    temp_base.mkdir()
    unrelated_sibling = temp_base / "keep_me_unrelated.txt"
    unrelated_sibling.write_text("DO_NOT_DELETE", encoding="utf-8")

    # Inject fake sensitive ambient vars into parent process to prove scrubbing
    monkeypatch.setenv("GEMINI_API_KEY", "FAKE_SECRET_GEMINI_KEY")
    monkeypatch.setenv("BRAVE_API_KEY", "FAKE_SECRET_BRAVE_KEY")
    monkeypatch.setenv("SMTP_PASSWORD", "FAKE_SECRET_SMTP_PWD")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--maxfail=99")
    monkeypatch.setenv("PYTEST_PLUGINS", "nonexistent_injected_plugin")

    # 1. Passing test checking scrubbed env, temp DB overrides, plugin autoload off, and warning preservation
    (fake_repo / "tests" / "test_scrub_and_warn.py").write_text(
        "import os, sys, warnings\n"
        "from pathlib import Path\n"
        "def test_env_and_warning():\n"
        "    assert 'GEMINI_API_KEY' not in os.environ\n"
        "    assert 'BRAVE_API_KEY' not in os.environ\n"
        "    assert 'SMTP_PASSWORD' not in os.environ\n"
        "    assert 'PYTEST_ADDOPTS' not in os.environ\n"
        "    assert 'PYTEST_PLUGINS' not in os.environ\n"
        "    assert os.environ.get('PYTEST_DISABLE_PLUGIN_AUTOLOAD') == '1'\n"
        "    assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
        "    assert os.environ.get('PYTHONNOUSERSITE') == '1'\n"
        "    assert os.environ.get('EMAIL_SEND_ENABLED') == 'false'\n"
        "    assert os.environ.get('OUTBOUND_SEND_ENABLED') == 'false'\n"
        "    assert os.environ['SALES_OUTREACH_DB'] == os.environ['SALESAI_DB_PATH'] == os.environ['SALESAI_CANDIDATES_DB']\n"
        "    assert os.environ['SALESAI_RESEARCH_CACHE_DB'] != os.environ['SALES_OUTREACH_DB']\n"
        "    assert Path(os.environ['SALESAI_API_SECRETS_DIR']).is_dir()\n"
        "    assert 'pytest_asyncio' not in sys.modules\n"
        "    warnings.warn('qa_preserved_warning_sentinel', UserWarning)\n",
        encoding="utf-8",
    )

    res_pass = qa_runner.run_isolated_qa(
        ["tests/test_scrub_and_warn.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        capture_output=True,
    )
    assert res_pass.returncode == 0, res_pass.stdout + res_pass.stderr
    assert "qa_preserved_warning_sentinel" in (res_pass.stdout + res_pass.stderr)

    # Verify runner cleaned up its own sqa_* dir while keeping unrelated sibling untouched
    assert unrelated_sibling.is_file()
    assert unrelated_sibling.read_text(encoding="utf-8") == "DO_NOT_DELETE"
    assert not list(temp_base.glob("sqa_*"))

    # 2. Failing test propagates non-zero exit code accurately
    (fake_repo / "tests" / "test_expected_fail.py").write_text(
        "def test_intentional_failure():\n"
        "    assert 1 == 2\n",
        encoding="utf-8",
    )
    res_fail = qa_runner.run_isolated_qa(
        ["tests/test_expected_fail.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        capture_output=True,
    )
    assert res_fail.returncode == 1
    assert unrelated_sibling.is_file()
    assert not list(temp_base.glob("sqa_*"))


def test_child_process_isolation_rejects_protected_roots_and_shell_bypass(tmp_path: Path) -> None:
    """run_isolated_subprocess blocks protected_roots, URIs, and shell=True before launching child."""
    synthetic_protected = (tmp_path / "child_protected_data").resolve()
    synthetic_protected.mkdir()
    safe_dir = (tmp_path / "child_safe").resolve()
    safe_dir.mkdir()
    safe_db = safe_dir / "child.db"

    with pytest.raises(PermissionError):
        run_isolated_subprocess(
            [sys.executable, "--version"],
            isolated_db_path=synthetic_protected / "sales_outreach.db",
            trusted_dir=tmp_path,
            protected_roots=[synthetic_protected],
        )

    with pytest.raises(ValueError):
        run_isolated_subprocess(
            [sys.executable, "--version"],
            isolated_db_path=safe_db,
            trusted_dir=safe_dir,
            shell=True,
        )

    # Valid child process executes with synchronized isolated DB env vars
    proc = run_isolated_subprocess(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['SALES_OUTREACH_DB'] == os.environ['SALESAI_DB_PATH'] == os.environ['SALESAI_CANDIDATES_DB'])",
        ],
        isolated_db_path=safe_db,
        trusted_dir=safe_dir,
        protected_roots=[synthetic_protected],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "True"


def test_git_repo_source_copy_excludes_unapproved_untracked_files_and_noconftest_is_guarded(
    tmp_path: Path,
) -> None:
    """Tracked-file copy skips arbitrary untracked files in config/backend; --noconftest still guards sqlite3."""
    git_repo = tmp_path / "git_dev_repo"
    (git_repo / "tests" / "support").mkdir(parents=True)
    (git_repo / "config").mkdir(parents=True)
    (git_repo / "backend").mkdir(parents=True)
    (git_repo / "scripts").mkdir(parents=True)
    (git_repo / "sales_engine").mkdir(parents=True)

    (git_repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (git_repo / "tests" / "support" / "__init__.py").write_text("", encoding="utf-8")
    (git_repo / "tests" / "support" / "isolated_subprocess.py").write_text(
        (_REPO_ROOT / "tests" / "support" / "isolated_subprocess.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (git_repo / "tests" / "conftest.py").write_text(
        (_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (git_repo / "config" / "tracked_ok.json").write_text('{"tracked": true}\n', encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(git_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "qa@example.invalid"], cwd=str(git_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "QA"], cwd=str(git_repo), check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "add",
            "tests/__init__.py",
            "tests/support/__init__.py",
            "tests/support/isolated_subprocess.py",
            "tests/conftest.py",
            "config/tracked_ok.json",
        ],
        cwd=str(git_repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(git_repo), check=True, capture_output=True)

    # Plant arbitrary untracked private files inside allowlisted directories
    (git_repo / "config" / "untracked_private_notes.json").write_text('{"secret": 1}\n', encoding="utf-8")
    (git_repo / "backend" / "local_notes.txt").write_text("PRIVATE\n", encoding="utf-8")

    # Add an untracked test target probing sqlite3 guard under --noconftest
    synthetic_protected = (tmp_path / "noconftest_protected_data").resolve()
    synthetic_protected.mkdir()
    forbidden_db = synthetic_protected / "sales_outreach.db"
    probe_rel = "tests/test_noconftest_guard_probe.py"
    (git_repo / probe_rel).write_text(
        "import sqlite3\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "def test_guard_active_under_noconftest_and_untracked_absent():\n"
        "    assert not Path('config/untracked_private_notes.json').exists()\n"
        "    assert not Path('backend/local_notes.txt').exists()\n"
        "    assert Path('config/tracked_ok.json').is_file()\n"
        f"    with pytest.raises(PermissionError, match='CRITICAL QA ISOLATION GUARD'):\n"
        f"        sqlite3.connect({str(forbidden_db)!r})\n",
        encoding="utf-8",
    )

    temp_base = tmp_path / "git_runner_temp"
    temp_base.mkdir()
    res = qa_runner.run_isolated_qa(
        [probe_rel],
        source_root=git_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        noconftest=True,
        extra_protected_roots=[synthetic_protected],
        capture_output=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not forbidden_db.exists()

    # Verify pytest_args cannot smuggle arbitrary plugins or override flags
    with pytest.raises(ValueError, match="forbidden"):
        qa_runner.run_isolated_qa(
            [probe_rel],
            source_root=git_repo,
            python_exe=Path(sys.executable),
            temp_base=temp_base,
            pytest_args=["-p", "pytest_asyncio"],
        )


def test_explicit_optional_async_plugin_loading_and_safety_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --plugin pytest_asyncio loads pytest_asyncio.plugin, executes async tests, rejects unapproved plugins, and preserves guards."""
    fake_repo = _create_synthetic_repo(tmp_path)
    temp_base = tmp_path / "async_plugin_temp"
    temp_base.mkdir()
    sibling_marker = temp_base / "sibling_keep.txt"
    sibling_marker.write_text("KEEP", encoding="utf-8")

    synthetic_protected = (tmp_path / "async_protected_data").resolve()
    synthetic_protected.mkdir()
    forbidden_db = synthetic_protected / "sales_outreach.db"

    # Inject secrets & plugin bypass env vars in parent to verify scrubbed plugin init
    monkeypatch.setenv("GEMINI_API_KEY", "FAKE_GEMINI_SECRET")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p some_unapproved_plugin")
    monkeypatch.setenv("PYTEST_PLUGINS", "evil_plugin_env")

    # A. Default mode (no --plugin): pytest_asyncio & pytest_asyncio.plugin remain unloaded
    default_probe = fake_repo / "tests" / "test_default_no_async_plugin.py"
    default_probe.write_text(
        "import sys\n"
        "def test_no_async_plugin_loaded_by_default():\n"
        "    assert 'pytest_asyncio' not in sys.modules\n"
        "    assert 'pytest_asyncio.plugin' not in sys.modules\n",
        encoding="utf-8",
    )

    # E. Rejects unknown names and unreviewed direct module paths
    for bad_plugin in ("unknown_plugin", "pytest_asyncio.plugin", "os"):
        with pytest.raises(ValueError, match="Unreviewed pytest plugin"):
            qa_runner.run_isolated_qa(
                ["tests/test_default_no_async_plugin.py"],
                source_root=fake_repo,
                python_exe=Path(sys.executable),
                temp_base=temp_base,
                plugins=[bad_plugin],
            )
    res_default = qa_runner.run_isolated_qa(
        ["tests/test_default_no_async_plugin.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        trace_plugins=True,
        capture_output=True,
    )
    assert res_default.returncode == 0, res_default.stdout + res_default.stderr
    assert "pytest_asyncio.plugin" not in (res_default.stdout + res_default.stderr)
    assert not list(temp_base.glob("sqa_*"))

    # B, C, F, G, H. Explicit approved pytest_asyncio (and duplicate deduction) registers real hooks,
    # awaits async coroutines, preserves env scrubbing + source isolation + SQLite guard, and produces no UnknownMarkWarning.
    async_pass_test = fake_repo / "tests" / "test_async_plugin_pass.py"
    async_pass_test.write_text(
        "import asyncio, os, sqlite3, sys\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "async def _compute_async():\n"
        "    await asyncio.sleep(0)\n"
        "    return 'async_awaited_ok'\n"
        "@pytest.mark.asyncio\n"
        "async def test_marked_async_coroutine_runs_and_guards_remain_active(request):\n"
        "    result = await _compute_async()\n"
        "    assert result == 'async_awaited_ok'\n"
        "    assert request.config.pluginmanager.hasplugin('pytest_asyncio.plugin')\n"
        "    assert os.environ.get('PYTEST_DISABLE_PLUGIN_AUTOLOAD') == '1'\n"
        "    assert 'GEMINI_API_KEY' not in os.environ\n"
        "    assert 'PYTEST_ADDOPTS' not in os.environ\n"
        "    assert 'PYTEST_PLUGINS' not in os.environ\n"
        "    assert not Path('.env').exists()\n"
        "    assert not Path('data').exists()\n"
        f"    with pytest.raises(PermissionError, match='CRITICAL QA ISOLATION GUARD'):\n"
        f"        sqlite3.connect({str(forbidden_db)!r})\n"
        "    print('ASYNC_PASS_MARKER:' + result)\n",
        encoding="utf-8",
    )
    res_async_pass = qa_runner.run_isolated_qa(
        ["tests/test_async_plugin_pass.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        plugins=["pytest_asyncio", "pytest_asyncio"],
        trace_plugins=True,
        extra_protected_roots=[synthetic_protected],
        pytest_args=["-s"],
        capture_output=True,
    )
    out_pass = res_async_pass.stdout + res_async_pass.stderr
    assert res_async_pass.returncode == 0, out_pass
    assert "ASYNC_PASS_MARKER:async_awaited_ok" in out_pass
    assert "pytest_asyncio.plugin" in out_pass
    assert "PytestUnknownMarkWarning" not in out_pass
    assert not forbidden_db.exists()
    assert sibling_marker.is_file()
    assert not list(temp_base.glob("sqa_*"))

    # Verify CLI `--plugin pytest_asyncio` argument parsing through qa_runner.main()
    # against the synthetic repo (disposable copies omit .venv, so resolve via Path(sys.executable)).
    cli_async_test = fake_repo / "tests" / "test_async_plugin_cli.py"
    cli_async_test.write_text(
        "import asyncio, pytest\n"
        "@pytest.mark.asyncio\n"
        "async def test_cli_async_plugin_smoke(request):\n"
        "    await asyncio.sleep(0)\n"
        "    assert request.config.pluginmanager.hasplugin('pytest_asyncio.plugin')\n",
        encoding="utf-8",
    )
    orig_run_isolated = qa_runner.run_isolated_qa

    def _run_for_fake_repo(*args, **kwargs):
        kwargs["source_root"] = fake_repo
        kwargs["python_exe"] = Path(sys.executable)
        return orig_run_isolated(*args, **kwargs)

    monkeypatch.setattr(qa_runner, "run_isolated_qa", _run_for_fake_repo)
    cli_exit = qa_runner.main(
        [
            "--plugin",
            "pytest_asyncio",
            "--temp-base",
            str(temp_base),
            "-q",
            "tests/test_async_plugin_cli.py",
        ]
    )
    assert cli_exit == 0
    assert not list(temp_base.glob("sqa_*"))

    # D, I. Deliberately failing async test propagates non-zero exit code and still cleans runner dir
    async_fail_test = fake_repo / "tests" / "test_async_plugin_fail.py"
    async_fail_test.write_text(
        "import asyncio, pytest\n"
        "@pytest.mark.asyncio\n"
        "async def test_marked_async_failure_returns_nonzero():\n"
        "    await asyncio.sleep(0)\n"
        "    assert 'actual' == 'expected'\n",
        encoding="utf-8",
    )
    res_async_fail = qa_runner.run_isolated_qa(
        ["tests/test_async_plugin_fail.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        plugins=["pytest_asyncio"],
        capture_output=True,
    )
    assert res_async_fail.returncode == 1
    assert "AssertionError" in (res_async_fail.stdout + res_async_fail.stderr)
    assert sibling_marker.read_text(encoding="utf-8") == "KEEP"
    assert not list(temp_base.glob("sqa_*"))


# =============================================================================
# 5. Explicitly Authorized Isolated Browser Cache Infrastructure (QA-01D-BROWSER-SETUP)
# =============================================================================


def _create_synthetic_chromium_cache(cache_dir: Path) -> Path:
    """Create a synthetic approved Chromium cache layout with a mock non-symlink binary."""
    if os.name == "nt":
        exe = cache_dir / "chromium-1255" / "chrome-win64" / "chrome.exe"
    else:
        exe = cache_dir / "chromium-1255" / "chrome-linux" / "chrome"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MOCK_CHROMIUM_BINARY")
    return cache_dir


def test_browser_cache_validation_rejects_external_protected_junction_and_missing_binaries(
    tmp_path: Path,
) -> None:
    """Unit checks (C, D, E, H): validate_playwright_browser_cache fails closed without downloading."""
    fake_repo = tmp_path / "dev_repo"
    fake_repo.mkdir()
    approved_cache = _create_synthetic_chromium_cache(tmp_path / "approved_pw_browsers")
    synthetic_protected = (tmp_path / "protected_ops_root").resolve()
    synthetic_protected.mkdir()

    # Approved cache with synthetic binary succeeds
    validated = qa_runner.validate_playwright_browser_cache(
        approved_cache,
        approved_cache=approved_cache,
        protected_roots=[synthetic_protected],
        repo_root=fake_repo,
    )
    assert validated == approved_cache.resolve()

    # C. Unexpected external cache path rejected
    external_cache = _create_synthetic_chromium_cache(tmp_path / "external_pw_browsers")
    with pytest.raises(PermissionError, match="Unapproved browser cache path"):
        qa_runner.validate_playwright_browser_cache(
            external_cache,
            approved_cache=approved_cache,
            protected_roots=[synthetic_protected],
            repo_root=fake_repo,
        )

    # D. Protected roots (and repo-internal cache) rejected
    protected_cache = _create_synthetic_chromium_cache(synthetic_protected / "pw-browsers")
    with pytest.raises(PermissionError, match="protected root"):
        qa_runner.validate_playwright_browser_cache(
            protected_cache,
            approved_cache=protected_cache,
            protected_roots=[synthetic_protected],
            repo_root=fake_repo,
        )

    repo_cache = _create_synthetic_chromium_cache(fake_repo / "pw-browsers")
    with pytest.raises(PermissionError, match="protected root"):
        qa_runner.validate_playwright_browser_cache(
            repo_cache,
            approved_cache=repo_cache,
            protected_roots=[synthetic_protected],
            repo_root=fake_repo,
        )

    # H. Missing cache directory or missing Chromium binary fails clearly without downloading
    missing_dir = tmp_path / "missing_pw_browsers"
    with pytest.raises(FileNotFoundError, match="does not exist"):
        qa_runner.validate_playwright_browser_cache(
            missing_dir,
            approved_cache=missing_dir,
            protected_roots=[synthetic_protected],
            repo_root=fake_repo,
        )

    empty_cache = tmp_path / "empty_pw_browsers"
    empty_cache.mkdir()
    with pytest.raises(FileNotFoundError, match="does not contain required Chromium binaries"):
        qa_runner.validate_playwright_browser_cache(
            empty_cache,
            approved_cache=empty_cache,
            protected_roots=[synthetic_protected],
            repo_root=fake_repo,
        )

    # E. Junction or symlink redirection in cache path rejected
    link_cache = tmp_path / "junction_pw_browsers"
    created_link = False
    try:
        os.symlink(approved_cache, link_cache, target_is_directory=True)
        created_link = True
    except OSError:
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_cache), str(approved_cache)],
                capture_output=True,
                text=True,
            )
            created_link = res.returncode == 0

    if created_link:
        try:
            with pytest.raises(PermissionError, match="symlink/junction"):
                qa_runner.validate_playwright_browser_cache(
                    link_cache,
                    approved_cache=approved_cache,
                    protected_roots=[synthetic_protected],
                    repo_root=fake_repo,
                )
        finally:
            if link_cache.exists() or os.path.islink(link_cache):
                if os.name == "nt":
                    subprocess.run(["cmd", "/c", "rmdir", str(link_cache)], capture_output=True)
                else:
                    link_cache.unlink()


def test_browser_cache_opt_in_preserves_env_scrubbing_sqlite_guards_plugins_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runner checks (A, B, F, G, I, J): default mode ignores ambient cache; opt-in browser mode preserves all guards."""
    fake_repo = _create_synthetic_repo(tmp_path)
    temp_base = tmp_path / "browser_runner_temp"
    temp_base.mkdir()
    sibling_keep = temp_base / "keep_browser_sibling.txt"
    sibling_keep.write_text("KEEP", encoding="utf-8")

    approved_cache = _create_synthetic_chromium_cache(tmp_path / "approved_qa_pw_browsers")
    synthetic_protected = (tmp_path / "browser_protected_data").resolve()
    synthetic_protected.mkdir()
    forbidden_db = synthetic_protected / "sales_outreach.db"

    # Inject ambient browser override and fake secrets into parent env
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "ambient_user_browsers"))
    monkeypatch.setenv("GEMINI_API_KEY", "FAKE_GEMINI_SECRET")
    monkeypatch.setenv("BRAVE_API_KEY", "FAKE_BRAVE_SECRET")
    monkeypatch.setenv("SMTP_PASSWORD", "FAKE_SMTP_SECRET")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p evil_ambient_plugin")
    monkeypatch.setenv("PYTEST_PLUGINS", "evil_ambient_plugin")

    # A. Default mode does NOT inherit ambient PLAYWRIGHT_BROWSERS_PATH
    default_probe = fake_repo / "tests" / "test_browser_default_probe.py"
    default_probe.write_text(
        "import os\n"
        "def test_no_ambient_browser_path_in_default_mode():\n"
        "    assert 'PLAYWRIGHT_BROWSERS_PATH' not in os.environ\n",
        encoding="utf-8",
    )
    res_default = qa_runner.run_isolated_qa(
        ["tests/test_browser_default_probe.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        capture_output=True,
    )
    assert res_default.returncode == 0, res_default.stdout + res_default.stderr
    assert not list(temp_base.glob("sqa_*"))

    # Smuggling PLAYWRIGHT_BROWSERS_PATH via extra_env or passing browser_cache_dir without opt-in fails closed
    with pytest.raises(ValueError, match="allow_browser_cache=True"):
        qa_runner.run_isolated_qa(
            ["tests/test_browser_default_probe.py"],
            source_root=fake_repo,
            python_exe=Path(sys.executable),
            temp_base=temp_base,
            browser_cache_dir=approved_cache,
        )
    with pytest.raises(ValueError, match="PLAYWRIGHT_BROWSERS_PATH"):
        qa_runner.run_isolated_qa(
            ["tests/test_browser_default_probe.py"],
            source_root=fake_repo,
            python_exe=Path(sys.executable),
            temp_base=temp_base,
            extra_env={"PLAYWRIGHT_BROWSERS_PATH": str(approved_cache)},
        )

    # I. Unapproved pytest plugins remain rejected in browser mode
    with pytest.raises(ValueError, match="Unreviewed pytest plugin"):
        qa_runner.run_isolated_qa(
            ["tests/test_browser_default_probe.py"],
            source_root=fake_repo,
            python_exe=Path(sys.executable),
            temp_base=temp_base,
            allow_browser_cache=True,
            approved_browser_cache=approved_cache,
            plugins=["unapproved_browser_plugin"],
        )

    # B, F, G, J. Explicit approved browser mode exposes ONLY approved cache while preserving scrubbing, SQLite guards, and cleanup
    browser_probe = fake_repo / "tests" / "test_browser_opt_in_probe.py"
    browser_probe.write_text(
        "import os, sqlite3\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "def test_browser_mode_env_and_sqlite_guard():\n"
        f"    assert Path(os.environ['PLAYWRIGHT_BROWSERS_PATH']).resolve() == Path({str(approved_cache.resolve())!r})\n"
        "    assert os.environ.get('PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD') == '1'\n"
        "    assert 'GEMINI_API_KEY' not in os.environ\n"
        "    assert 'BRAVE_API_KEY' not in os.environ\n"
        "    assert 'SMTP_PASSWORD' not in os.environ\n"
        "    assert 'PYTEST_ADDOPTS' not in os.environ\n"
        "    assert 'PYTEST_PLUGINS' not in os.environ\n"
        "    assert os.environ.get('PYTEST_DISABLE_PLUGIN_AUTOLOAD') == '1'\n"
        "    assert os.environ.get('EMAIL_SEND_ENABLED') == 'false'\n"
        "    assert os.environ.get('OUTBOUND_SEND_ENABLED') == 'false'\n"
        f"    with pytest.raises(PermissionError, match='CRITICAL QA ISOLATION GUARD'):\n"
        f"        sqlite3.connect({str(forbidden_db)!r})\n",
        encoding="utf-8",
    )
    res_browser = qa_runner.run_isolated_qa(
        ["tests/test_browser_opt_in_probe.py"],
        source_root=fake_repo,
        python_exe=Path(sys.executable),
        temp_base=temp_base,
        allow_browser_cache=True,
        approved_browser_cache=approved_cache,
        extra_protected_roots=[synthetic_protected],
        capture_output=True,
    )
    assert res_browser.returncode == 0, res_browser.stdout + res_browser.stderr
    assert not forbidden_db.exists()
    assert sibling_keep.read_text(encoding="utf-8") == "KEEP"
    assert not list(temp_base.glob("sqa_*"))
