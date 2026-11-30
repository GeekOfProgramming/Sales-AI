"""
Pytest configuration and pre-collection safety controls for SalesAI (QA-01A).

Strict Isolation Policy:
- NEVER opens, reads, dumps, or hashes the operational SQLite database
  (C:/Sales-AI/SalesAI/data/sales_outreach.db or repo data/sales_outreach.db).
- Installs preventive SQLite connection guards BEFORE test-module collection
  via `pytest_configure` (not merely inside an autouse fixture).
- Rejects direct unisolated `pytest` invocations before collecting test modules;
  use `python scripts/run_isolated_qa.py <test_modules...>` or set explicit
  approved temporary DB environment overrides.
- Skips `@pytest.mark.live` tests by default unless `SALESAI_QA_ALLOW_LIVE=1`.
- Provides explicit opt-in authenticated TestClient fixtures (never autouse).
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import secrets
import sys
import tempfile
import types
from typing import Iterator

import pytest

from tests.support.isolated_subprocess import (
    DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT,
    QA_ALLOW_LIVE_ENV,
    QA_ALLOWED_ROOT_ENV,
    QA_ISOLATION_MARKER_ENV,
    QA_PROTECTED_ROOTS_ENV,
    _CANONICAL_DB_KEYS,
    _REPO_ROOT,
    _is_strictly_within,
    _to_normcase_path,
    install_sqlite_connection_guard,
    is_path_prohibited_for_qa,
    uninstall_sqlite_connection_guard,
)

try:
    import ollama  # noqa: F401
except ImportError:
    mock_ollama = types.ModuleType("ollama")
    mock_ollama.Client = None  # type: ignore[attr-defined]
    sys.modules["ollama"] = mock_ollama


def _collect_protected_roots() -> tuple[Path, ...]:
    """Assemble protected data/operational roots without inspecting their contents."""
    roots: list[Path] = []
    if os.name == "nt":
        roots.append(DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT)
    roots.append(_REPO_ROOT / "data")
    try:
        cwd_data = Path.cwd().resolve() / "data"
        roots.append(cwd_data)
    except (OSError, RuntimeError):
        pass

    env_roots = os.environ.get(QA_PROTECTED_ROOTS_ENV, "")
    if env_roots:
        for entry in env_roots.split(os.pathsep):
            cleaned = entry.strip()
            if cleaned:
                roots.append(Path(cleaned))

    deduped: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        try:
            res = r.resolve()
        except (OSError, RuntimeError):
            res = Path(os.path.abspath(str(r)))
        key = os.path.normcase(str(res))
        if key not in seen:
            seen.add(key)
            deduped.append(res)
    return tuple(deduped)


def _has_approved_isolated_db_env(protected_roots: tuple[Path, ...]) -> tuple[bool, str]:
    """
    Verify that the current pytest process was launched inside an approved isolated QA
    environment BEFORE any test module is imported or collected.
    """
    allowed_base_raw = os.environ.get(QA_ALLOWED_ROOT_ENV) or tempfile.gettempdir()
    try:
        allowed_base = _to_normcase_path(Path(allowed_base_raw).resolve())
    except (OSError, RuntimeError):
        return False, "Unable to resolve approved temporary boundary directory."

    marker_active = os.environ.get(QA_ISOLATION_MARKER_ENV) == "1"

    values: list[Path] = []
    for key in _CANONICAL_DB_KEYS:
        raw_val = os.environ.get(key)
        if not raw_val or not raw_val.strip():
            return (
                False,
                f"Required isolated DB override '{key}' is unset or empty.",
            )
        p = Path(raw_val)
        if not p.is_absolute():
            return (
                False,
                f"Isolated DB override '{key}' must be an absolute temporary path, got '{raw_val}'.",
            )
        try:
            resolved = p.resolve()
        except (OSError, RuntimeError):
            return False, f"Isolated DB override '{key}' could not be resolved safely."
        violation = is_path_prohibited_for_qa(resolved, protected_roots=protected_roots)
        if violation is not None:
            return False, f"Isolated DB override '{key}' rejected: {violation}"
        if not _is_strictly_within(_to_normcase_path(resolved), allowed_base):
            return (
                False,
                f"Isolated DB override '{key}' ('{resolved}') escapes approved temp root '{allowed_base}'.",
            )
        values.append(_to_normcase_path(resolved))

    if len(set(values)) != 1:
        return (
            False,
            "Isolated DB overrides (SALES_OUTREACH_DB, SALESAI_DB_PATH, SALESAI_CANDIDATES_DB) "
            "must resolve to the same synthetic temporary DB path.",
        )

    if not marker_active:
        # Still permit explicitly pre-configured isolated temp-DB runs while enforcing
        # all path, protected-root, and temp-boundary checks above.
        return True, "explicit-temp-db-env"

    return True, "isolated-qa-runner"


def _apply_pre_collection_offline_defaults() -> None:
    """Ensure offline killswitches and non-operational cache/secret overrides exist pre-collection."""
    os.environ.setdefault("EMAIL_SEND_ENABLED", "false")
    os.environ.setdefault("OUTBOUND_SEND_ENABLED", "false")
    os.environ.setdefault("PILOT_ALLOW_LIVE_SEND", "false")
    os.environ.setdefault("OUTBOUND_AUTO_SENT_RECONCILE", "false")
    os.environ.setdefault("SALESAI_BUDGET_ENABLED", "false")
    os.environ.setdefault("SALESAI_LLM_GATEWAY_ENABLED", "false")
    os.environ.setdefault("SALESAI_ANALYSIS_AUTH_SECRET", secrets.token_hex(32))
    os.environ.setdefault("PREVIEW_SIGNING_SECRET", secrets.token_hex(32))


def pytest_configure(config: pytest.Config) -> None:
    """
    Pre-collection safety boundary executed by pytest BEFORE collecting or importing
    any test module:
    1. Verifies the process has an approved isolated temporary database configuration.
    2. Installs the preventive `sqlite3.connect` guard blocking all operational/protected
       roots (including read-only URIs) before any module-level code can execute.
    3. Applies offline killswitch defaults before application imports.
    """
    protected_roots = _collect_protected_roots()
    ok, reason = _has_approved_isolated_db_env(protected_roots)
    if not ok:
        raise pytest.UsageError(
            "CRITICAL QA SAFETY GUARD: Direct unisolated pytest execution is blocked before "
            f"test collection ({reason}).\n"
            "Run reviewed test modules through the isolated QA runner:\n"
            "  python scripts/run_isolated_qa.py <tests/test_module.py ...>"
        )

    _apply_pre_collection_offline_defaults()
    install_sqlite_connection_guard(protected_roots=protected_roots)


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore original `sqlite3.connect` cleanly on pytest teardown."""
    uninstall_sqlite_connection_guard()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip live external-service tests during default offline QA runs."""
    if os.environ.get(QA_ALLOW_LIVE_ENV) == "1":
        return
    skip_live = pytest.mark.skip(
        reason="Live external-provider tests are disabled in default offline QA runs "
        "(set SALESAI_QA_ALLOW_LIVE=1 only for explicitly authorized live validation)."
    )
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(scope="session", autouse=True)
def guard_operational_db() -> Iterator[None]:
    """
    Session-level preventive SQLite isolation guard.
    Does NOT open, read, dump, or hash any operational database.
    """
    protected_roots = _collect_protected_roots()
    install_sqlite_connection_guard(protected_roots=protected_roots)
    yield


@pytest.fixture(autouse=True)
def default_test_env(request, monkeypatch, tmp_path):
    """
    Ensure each test executes against a fresh isolated temporary SQLite database,
    isolated research cache DB, empty temporary API-secrets directory, and disabled
    external sending/provider flags.
    """
    test_db = str(tmp_path / "isolated_test_sales.db")
    research_db = str(tmp_path / "isolated_research_cache.db")
    api_secrets_dir = tmp_path / "api_secrets"
    api_secrets_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SALES_OUTREACH_DB", test_db)
    monkeypatch.setenv("SALESAI_DB_PATH", test_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", test_db)
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", research_db)
    monkeypatch.setenv("SALESAI_API_SECRETS_DIR", str(api_secrets_dir))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("OUTBOUND_AUTO_SENT_RECONCILE", "false")
    monkeypatch.setenv("SALESAI_BUDGET_ENABLED", "false")
    monkeypatch.setenv("SALESAI_LLM_GATEWAY_ENABLED", "false")

    fspath_str = str(request.node.fspath)
    if "test_phase10_5" in fspath_str:
        monkeypatch.setenv("SMTP_FROM_EMAIL", "sales@pybim.it")
        monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "sales@pybim.it,outreach@pybim.com")
        monkeypatch.setenv("OUTREACH_SENDER_EMAIL", "sales@pybim.it")
    else:
        if "SMTP_FROM_EMAIL" not in os.environ or os.environ.get("SMTP_FROM_EMAIL") == "sales@pybim.it":
            monkeypatch.setenv("SMTP_FROM_EMAIL", "outreach@pybim.com")
        if "SMTP_ALLOWED_SENDERS" not in os.environ or os.environ.get("SMTP_ALLOWED_SENDERS") == "sales@pybim.it":
            monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "outreach@pybim.com,sales@pybim.it")

    # Anchor Phase 5 lead aggregation time to test snapshot baseline (2026-09-30)
    if "test_phase5_" in request.node.name or "test_phase5_acceptance" in fspath_str:
        try:
            import sales_engine.leads.lead_aggregator as la

            class FixedDateTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 9, 30, 12, 0, 0)

            monkeypatch.setattr(la, "datetime", FixedDateTime)
        except Exception:
            pass

    yield


# =============================================================================
# Explicit Opt-In Authenticated TestClient Fixtures (NEVER autouse)
# =============================================================================


@pytest.fixture
def admin_client(tmp_path: Path):
    """Explicit opt-in TestClient logged in as a synthetic admin against a temp SQLite DB."""
    from tests.support.authenticated_client import open_authenticated_test_client

    with open_authenticated_test_client(
        tmp_path / "qa_admin_auth.db",
        role="admin",
        centralized=False,
        trusted_dir=tmp_path,
    ) as session:
        yield session


@pytest.fixture
def operator_client(tmp_path: Path):
    """Explicit opt-in TestClient logged in as a synthetic operator against a temp SQLite DB."""
    from tests.support.authenticated_client import open_authenticated_test_client

    with open_authenticated_test_client(
        tmp_path / "qa_operator_auth.db",
        role="operator",
        centralized=False,
        trusted_dir=tmp_path,
    ) as session:
        yield session


@pytest.fixture
def unauthenticated_client(tmp_path: Path):
    """Explicit opt-in unauthenticated TestClient (with provisioned synthetic admin in DB)."""
    from tests.support.authenticated_client import open_authenticated_test_client

    with open_authenticated_test_client(
        tmp_path / "qa_unauth.db",
        role="admin",
        provision_user=True,
        login=False,
        centralized=False,
        trusted_dir=tmp_path,
    ) as session:
        yield session


@pytest.fixture
def centralized_admin_client(tmp_path: Path):
    """Explicit opt-in TestClient logged in as synthetic admin on a CENTRALIZED_OPERATIONAL app."""
    from tests.support.authenticated_client import open_authenticated_test_client

    synthetic_protected = tmp_path / "synthetic_protected_ops_data"
    with open_authenticated_test_client(
        tmp_path / "qa_centralized_admin.db",
        role="admin",
        centralized=True,
        trusted_dir=tmp_path,
        protected_roots=[synthetic_protected],
    ) as session:
        yield session


@pytest.fixture
def centralized_operator_client(tmp_path: Path):
    """Explicit opt-in TestClient logged in as synthetic operator on a CENTRALIZED_OPERATIONAL app."""
    from tests.support.authenticated_client import open_authenticated_test_client

    synthetic_protected = tmp_path / "synthetic_protected_ops_data"
    with open_authenticated_test_client(
        tmp_path / "qa_centralized_operator.db",
        role="operator",
        centralized=True,
        trusted_dir=tmp_path,
        protected_roots=[synthetic_protected],
    ) as session:
        yield session
