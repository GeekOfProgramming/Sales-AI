"""
tests/test_operational_startup_contract.py

DB-FINAL-C-ACTIVATION operational HTTP startup contract tests.

Covers Contracts A through J:
- A: Centralized ASGI factory activates CENTRALIZED_OPERATIONAL runtime & serves HTTP.
- B: Legacy create_app() and backend.main:app preserve legacy inactive runtime contract.
- C: Conflicting DB env vars fail closed with zero mutation of either DB.
- D: Missing DB file fails closed without creating any DB file.
- E: Fresh subprocess import of backend.main / factory creates zero DB files and does not run lifespan.
- F: Distinct disposable CWD resolves the exact same canonical DB identity.
- G: Post-startup env drift is rejected fail-closed by runtime consistency guard.
- H: --early-release-safe enforces all three send-off flags, fails closed on truthy flags, zero outbound jobs.
- I: start_server.py CLI/preflight wiring and run_sales_ai.ps1 parameter forwarding.
- J: Real isolated Uvicorn subprocess startup, login, authenticated request, clean shutdown, and restart persistence.

Zero operational database access, zero live LLM/Search/Crawl/IMAP/SMTP,
zero DPAPI access, and synthetic operator accounts only.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

import backend.main as main_mod
import backend.operator_auth as auth_mod
import backend.sales_ui.router as router_mod
from sales_engine.analytics import AnalyticsStore
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.db_resolver import (
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ResolutionPolicy,
)
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.store import InboxStore
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.review_store import ReviewStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_launcher_root() -> Path:
    """Locate the development repo root containing start_server.py and run_sales_ai.ps1."""
    if (REPO_ROOT / "start_server.py").is_file():
        return REPO_ROOT
    venv_parent = Path(sys.executable).resolve().parents[2]
    if (venv_parent / "start_server.py").is_file():
        return venv_parent
    raise FileNotFoundError(
        f"Unable to locate start_server.py in {REPO_ROOT} or {venv_parent}"
    )


def _load_start_server_module():
    launcher_root = _resolve_launcher_root()
    spec = importlib.util.spec_from_file_location(
        "start_server",
        launcher_root / "start_server.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["start_server"] = module
    spec.loader.exec_module(module)
    return module


LAUNCHER_ROOT = _resolve_launcher_root()
start_server = _load_start_server_module()
SYNTH_JWT_SECRET = "synth-c-activation-jwt-key-1a2b3c4d5e6f708192a3b4c5d6e7f809"
DB_ENV_VARS = (
    "SALES_OUTREACH_DB",
    "SALESAI_DB_PATH",
    "SALESAI_CANDIDATES_DB",
    "SALESAI_OPERATIONAL_DB_PATH",
)
SEND_FLAG_VARS = (
    "OUTBOUND_SEND_ENABLED",
    "EMAIL_SEND_ENABLED",
    "PILOT_ALLOW_LIVE_SEND",
)


def _reset_process_singletons() -> None:
    auth_mod._auth_service = None
    auth_mod._auth_service_cache_meta = None
    main_mod._discovery_store_inst = None
    main_mod._discovery_registry_inst = None
    main_mod._discovery_classifier_inst = None
    main_mod._discovery_engine_inst = None
    main_mod._discovery_cache_key = None


def _seed_synthetic_db(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    CandidateStore(db_path=str(db_path))
    ReviewStore(db_path=str(db_path))
    InboxStore(db_path=str(db_path))
    MailboxRepository(db_path=str(db_path), auto_migrate=True)
    OutboundQueueStore(db_path=str(db_path), auto_apply_schema=True)
    AnalyticsStore(db_path=str(db_path))
    auth_svc = auth_mod.OperatorAuthService(db_path=str(db_path))
    auth_svc.create_user("synth_op", "OperPass!2026", role="operator", full_name="Synthetic Operator")
    return db_path.resolve()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_http_200(url: str, proc: subprocess.Popen, timeout_seconds: float = 20.0) -> str:
    deadline = time.monotonic() + timeout_seconds
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stdout_out, stderr_out = proc.communicate(timeout=5)
            raise AssertionError(
                f"Subprocess exited prematurely with code {proc.returncode}.\n"
                f"STDOUT:\n{stdout_out}\nSTDERR:\n{stderr_out}"
            )
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_err = exc
        time.sleep(0.25)
    raise AssertionError(f"Timed out waiting for {url} (last error: {last_err!r})")


@pytest.fixture(autouse=True)
def _clean_env_and_singletons(monkeypatch: pytest.MonkeyPatch):
    _reset_process_singletons()
    monkeypatch.setenv("MAILBOX_PROVIDER", "mock")
    monkeypatch.setenv("PYBIM_SECRET_KEY", SYNTH_JWT_SECRET)
    for var in DB_ENV_VARS + SEND_FLAG_VARS + (
        "PYBIM_ADMIN_USER",
        "PYBIM_ADMIN_PASSWORD",
        "PYBIM_ALLOW_LEGACY_ADMIN",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    _reset_process_singletons()


def test_contract_a_centralized_factory_activates_runtime_and_serves_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _seed_synthetic_db(tmp_path / "centralized_a.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))

    app = main_mod.create_centralized_operational_app()
    assert app.state.db_runtime_spec is not None
    assert app.state.db_runtime_spec["policy"] is ResolutionPolicy.CENTRALIZED_OPERATIONAL
    assert app.state.db_runtime_spec["require_existing_db"] is True

    with TestClient(app) as client:
        active_cfg = app.state.db_runtime_holder.active_config
        assert active_cfg is not None
        assert active_cfg.policy is ResolutionPolicy.CENTRALIZED_OPERATIONAL
        assert os.path.normcase(active_cfg.db_path_str) == os.path.normcase(str(db_path))

        login_page = client.get("/sales/login")
        assert login_page.status_code == 200
        csrf_token = client.cookies.get(router_mod.CSRF_COOKIE_NAME)
        assert csrf_token

        login_resp = client.post(
            "/sales/login",
            data={
                "username": "synth_op",
                "password": "OperPass!2026",
                "csrf_token": csrf_token,
                "next": "/sales/leads",
            },
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        assert client.cookies.get(auth_mod.SESSION_COOKIE_NAME)

        leads_resp = client.get("/sales/leads")
        assert leads_resp.status_code == 200


def test_contract_b_legacy_app_and_default_factory_remain_legacy():
    assert getattr(main_mod.app.state, "db_runtime_spec", None) is None
    legacy_instance = main_mod.create_app()
    assert legacy_instance.state.db_runtime_spec is None


def test_contract_c_conflicting_db_env_vars_fail_closed_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_a = _seed_synthetic_db(tmp_path / "conflict_a.db")
    db_b = _seed_synthetic_db(tmp_path / "conflict_b.db")
    hash_a_before = _sha256_file(db_a)
    hash_b_before = _sha256_file(db_b)

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))

    with pytest.raises(DatabaseConfigurationConflictError):
        start_server.preflight_centralized_operational_startup(env=os.environ)

    rc = start_server.main(["--centralized-operational"])
    assert rc == 2

    app = main_mod.create_centralized_operational_app()
    with pytest.raises(DatabaseConfigurationConflictError):
        with TestClient(app):
            pass

    assert _sha256_file(db_a) == hash_a_before
    assert _sha256_file(db_b) == hash_b_before


def test_contract_d_missing_db_fails_closed_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    missing_dir = tmp_path / "nonexistent_dir"
    missing_db = missing_dir / "missing.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(missing_db))

    with pytest.raises(DatabaseResolutionError):
        start_server.preflight_centralized_operational_startup(env=os.environ)

    rc = start_server.main(["--centralized-operational"])
    assert rc == 2

    app = main_mod.create_centralized_operational_app()
    with pytest.raises(DatabaseResolutionError):
        with TestClient(app):
            pass

    assert not missing_db.exists()
    assert not missing_dir.exists()


def test_contract_e_fresh_subprocess_import_creates_zero_db_files_and_no_lifespan(
    tmp_path: Path,
):
    target_db = tmp_path / "never_created.db"
    probe_cwd = tmp_path / "import_cwd"
    probe_cwd.mkdir()

    env = os.environ.copy()
    for var in DB_ENV_VARS:
        env.pop(var, None)
    env["SALES_OUTREACH_DB"] = str(target_db)
    env["PYTHONPATH"] = str(REPO_ROOT)

    code = (
        "import backend.main as m; "
        "inst = m.create_centralized_operational_app(); "
        "assert inst.state.db_runtime_started is False; "
        "assert inst.state.db_runtime_holder.active_config is None; "
        "print('IMPORT_OK')"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(probe_cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    assert "IMPORT_OK" in res.stdout
    assert not target_db.exists()
    assert not (probe_cwd / "data").exists()


def test_contract_f_distinct_cwd_resolves_same_canonical_db_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _seed_synthetic_db(tmp_path / "canonical_cwd.db")
    other_cwd = tmp_path / "distinct_cwd"
    other_cwd.mkdir()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    cfg_from_repo = start_server.preflight_centralized_operational_startup(env=os.environ)

    monkeypatch.chdir(other_cwd)
    cfg_from_other = start_server.preflight_centralized_operational_startup(env=os.environ)

    assert cfg_from_repo.is_equivalent_to(cfg_from_other)
    assert os.path.normcase(cfg_from_other.db_path_str) == os.path.normcase(str(db_path))
    assert not (other_cwd / "data").exists()


def test_contract_g_post_startup_env_drift_rejected_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_a = _seed_synthetic_db(tmp_path / "drift_a.db")
    db_b = _seed_synthetic_db(tmp_path / "drift_b.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))

    app = main_mod.create_centralized_operational_app()
    with TestClient(app) as client:
        r_get = client.get("/sales/login")
        assert r_get.status_code == 200
        csrf_token = client.cookies.get(router_mod.CSRF_COOKIE_NAME)
        assert csrf_token
        login_resp = client.post(
            "/sales/login",
            data={
                "username": "synth_op",
                "password": "OperPass!2026",
                "csrf_token": csrf_token,
                "next": "/sales/leads",
            },
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        assert client.get("/sales/leads").status_code == 200

        # Mutate primary DB env var after centralized lifespan initialization
        monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
        drifted_resp = client.get("/sales/leads")
        assert drifted_resp.status_code == 503


def test_contract_h_early_release_safe_enforces_send_off_and_rejects_truthy_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _seed_synthetic_db(tmp_path / "send_safe.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))

    # 1. Unset flags are pinned to "false"
    sandbox_env: dict[str, str] = {}
    effective = start_server.enforce_early_release_send_safety(sandbox_env)
    assert effective == {
        "OUTBOUND_SEND_ENABLED": "false",
        "EMAIL_SEND_ENABLED": "false",
        "PILOT_ALLOW_LIVE_SEND": "false",
    }
    assert sandbox_env == effective

    # 2. Any truthy flag fails closed
    for flag_name in SEND_FLAG_VARS:
        for bad_val in ("true", "1", "yes", "on"):
            with pytest.raises(RuntimeError, match=flag_name):
                start_server.enforce_early_release_send_safety({flag_name: bad_val})

        monkeypatch.setenv(flag_name, "true")
        rc = start_server.main(["--centralized-operational", "--early-release-safe"])
        assert rc == 2
        monkeypatch.delenv(flag_name, raising=False)

    # 3. Verify zero outbound queue jobs exist in the DB
    with sqlite3.connect(str(db_path)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0]
    assert count == 0


def test_contract_i_cli_wiring_and_ps1_launcher_parameter_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _seed_synthetic_db(tmp_path / "cli_wiring.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))

    # --db-path without --centralized-operational fails closed
    assert start_server.main(["--db-path", str(db_path)]) == 2

    # Centralized operational wiring selects factory=True, reload=False
    captured_centralized: dict = {}

    def _fake_uvicorn_run(**kwargs):
        captured_centralized.update(kwargs)

    with patch.object(start_server.uvicorn, "run", side_effect=_fake_uvicorn_run):
        rc = start_server.main(
            [
                "--centralized-operational",
                "--early-release-safe",
                "--db-path",
                str(db_path),
                "--host",
                "127.0.0.1",
                "--port",
                "8765",
            ]
        )
    assert rc == 0
    assert captured_centralized == {
        "app": "backend.main:create_centralized_operational_app",
        "host": "127.0.0.1",
        "port": 8765,
        "factory": True,
        "reload": False,
        "log_level": "info",
    }
    assert os.environ.get("OUTBOUND_SEND_ENABLED") == "false"
    assert os.environ.get("EMAIL_SEND_ENABLED") == "false"
    assert os.environ.get("PILOT_ALLOW_LIVE_SEND") == "false"

    # Legacy wiring preserves backend.main:app and reload=True
    captured_legacy: dict = {}
    with patch.object(start_server.uvicorn, "run", side_effect=lambda **kw: captured_legacy.update(kw)):
        rc_legacy = start_server.main(["--host", "127.0.0.1", "--port", "8766"])
    assert rc_legacy == 0
    assert captured_legacy == {
        "app": "backend.main:app",
        "host": "127.0.0.1",
        "port": 8766,
        "reload": True,
        "log_level": "info",
    }

    # Static verification of run_sales_ai.ps1 parameter forwarding
    ps1_text = (LAUNCHER_ROOT / "run_sales_ai.ps1").read_text(encoding="utf-8")
    assert "[switch]$CentralizedOperational" in ps1_text
    assert "[switch]$EarlyReleaseSafe" in ps1_text
    assert '[string]$DbPath = ""' in ps1_text
    assert "--centralized-operational" in ps1_text
    assert "--early-release-safe" in ps1_text
    assert "--db-path" in ps1_text


def test_contract_j_real_isolated_subprocess_startup_and_restart_persistence(
    tmp_path: Path,
):
    db_path = _seed_synthetic_db(tmp_path / "live_subprocess.db")
    other_cwd = tmp_path / "server_cwd"
    other_cwd.mkdir()

    env = os.environ.copy()
    for var in DB_ENV_VARS + SEND_FLAG_VARS:
        env.pop(var, None)
    env["SALES_OUTREACH_DB"] = str(db_path)
    env["MAILBOX_PROVIDER"] = "mock"
    env["PYBIM_SECRET_KEY"] = SYNTH_JWT_SECRET
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    def _run_server_session(port: int) -> tuple[str, str]:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(LAUNCHER_ROOT / "start_server.py"),
                "--centralized-operational",
                "--early-release-safe",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(other_cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            login_html = _wait_for_http_200(f"{base_url}/sales/login", proc, timeout_seconds=25.0)
            assert "Sales" in login_html or "login" in login_html.lower()

            cj = CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            with opener.open(f"{base_url}/sales/login", timeout=10.0) as get_resp:
                assert get_resp.status == 200
            csrf_token = next(
                (c.value for c in cj if c.name == router_mod.CSRF_COOKIE_NAME),
                None,
            )
            assert csrf_token

            form_data = urllib.parse.urlencode(
                {
                    "username": "synth_op",
                    "password": "OperPass!2026",
                    "csrf_token": csrf_token,
                    "next": "/sales/leads",
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/sales/login",
                data=form_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with opener.open(req, timeout=10.0) as resp:
                assert resp.status == 200
                body = resp.read().decode("utf-8", errors="replace")
                assert len(body) > 0

            with opener.open(f"{base_url}/sales/leads", timeout=10.0) as leads_resp:
                assert leads_resp.status == 200
        finally:
            proc.terminate()
            try:
                stdout_out, stderr_out = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout_out, stderr_out = proc.communicate(timeout=5)
        return stdout_out, stderr_out

    # First startup + authenticated request + clean shutdown
    port1 = _find_free_loopback_port()
    out1, _ = _run_server_session(port1)
    assert "CENTRALIZED_OPERATIONAL" in out1
    assert "SEND-OFF ENFORCED" in out1
    assert not (other_cwd / "data").exists()

    # Second startup against the exact same disposable DB (restart persistence)
    port2 = _find_free_loopback_port()
    out2, _ = _run_server_session(port2)
    assert "CENTRALIZED_OPERATIONAL" in out2
    assert "SEND-OFF ENFORCED" in out2
    assert not (other_cwd / "data").exists()

    # Zero outbound queue jobs created
    with sqlite3.connect(str(db_path)) as conn:
        job_count = conn.execute("SELECT COUNT(*) FROM outbound_jobs").fetchone()[0]
    assert job_count == 0


def test_contract_k_operational_db_env_conflicts_never_silently_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_a = _seed_synthetic_db(tmp_path / "op_env_a.db")
    db_b = _seed_synthetic_db(tmp_path / "op_env_b.db")
    hash_a = _sha256_file(db_a)
    hash_b = _sha256_file(db_b)

    # 1. Conflicting SALESAI_OPERATIONAL_DB_PATH vs --db-path fails closed without overwriting env
    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(db_a))
    with pytest.raises(DatabaseConfigurationConflictError):
        start_server.preflight_centralized_operational_startup(db_path=str(db_b), env=os.environ)

    rc = start_server.main(["--centralized-operational", "--db-path", str(db_b)])
    assert rc == 2
    assert os.environ.get("SALESAI_OPERATIONAL_DB_PATH") == str(db_a)

    # 2. Conflicting SALESAI_OPERATIONAL_DB_PATH vs SALES_OUTREACH_DB fails closed without popping env
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    with pytest.raises(DatabaseConfigurationConflictError):
        start_server.preflight_centralized_operational_startup(env=os.environ)
    rc2 = start_server.main(["--centralized-operational"])
    assert rc2 == 2
    assert os.environ.get("SALESAI_OPERATIONAL_DB_PATH") == str(db_a)

    # 3. Conflicting SALESAI_OPERATIONAL_DB_PATH vs SALESAI_CANDIDATES_DB fails closed
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_b))
    with pytest.raises(DatabaseConfigurationConflictError):
        start_server.preflight_centralized_operational_startup(env=os.environ)
    monkeypatch.delenv("SALESAI_CANDIDATES_DB", raising=False)

    # 4. Equivalent SALESAI_OPERATIONAL_DB_PATH + --db-path succeeds and matches lifespan identity
    alias_a = str(db_a.parent / "." / db_a.name)
    cfg = start_server.preflight_centralized_operational_startup(
        db_path=alias_a,
        env=os.environ,
        repo_root=REPO_ROOT,
    )
    assert os.path.normcase(cfg.db_path_str) == os.path.normcase(str(db_a))
    app = main_mod.create_centralized_operational_app()
    with TestClient(app):
        active = app.state.db_runtime_holder.active_config
        assert active is not None
        assert cfg.normalized_identity == active.normalized_identity
        assert cfg.policy is active.policy
        assert cfg.is_equivalent_to(active)

    assert _sha256_file(db_a) == hash_a
    assert _sha256_file(db_b) == hash_b


def test_contract_l_malformed_send_flags_and_invalid_db_paths_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _seed_synthetic_db(tmp_path / "malformed_guard.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))

    # Unknown / malformed values for any send flag cannot bypass send-off enforcement
    for flag_name in SEND_FLAG_VARS:
        for malformed in ("maybe", "enabled", "2", "TRUE ", "nonfalse"):
            with pytest.raises(RuntimeError, match=flag_name):
                start_server.enforce_early_release_send_safety({flag_name: malformed})
            monkeypatch.setenv(flag_name, malformed)
            assert start_server.main(["--centralized-operational", "--early-release-safe"]) == 2
            monkeypatch.delenv(flag_name, raising=False)

    # Invalid / empty / :memory: operational DB paths fail closed
    for bad_db in ("", "   ", ":memory:"):
        monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", bad_db)
        with pytest.raises(DatabaseResolutionError):
            start_server.preflight_centralized_operational_startup(env=os.environ)
        assert start_server.main(["--centralized-operational"]) == 2
    monkeypatch.delenv("SALESAI_OPERATIONAL_DB_PATH", raising=False)
