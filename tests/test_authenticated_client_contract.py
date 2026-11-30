"""
tests/test_authenticated_client_contract.py
QA-01A focused contract tests for `tests/support/authenticated_client.py` and
explicit opt-in authenticated fixtures in `tests/conftest.py`.

Verifies:
- Synthetic admin and operator login via real `/sales/login` + `sales_session` cookie
- Valid session access to protected browser & API routes
- Unauthorized request rejection (303 browser / 401 API)
- Admin/operator RBAC separation (403 on `/sales/users` for operator, 200 for admin)
- Invalid/tampered session cookie rejection
- Logout and server-side session revocation
- Zero-user fail-closed protected-route denial (503)
- CSRF token enforcement on mutating routes (403 without token, 303 with token)
- Legacy-default and explicit CENTRALIZED_OPERATIONAL FastAPI app compatibility
- Strict non-access to operational databases
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.operator_auth import SESSION_COOKIE_NAME
from sales_engine.db_resolver import ResolutionPolicy
from tests.support.authenticated_client import (
    open_authenticated_test_client,
)


def test_synthetic_admin_and_operator_login_rbac_and_csrf_legacy_app(tmp_path: Path) -> None:
    """Real login, session access, admin/operator separation, invalid session, CSRF, and logout on legacy app."""
    db_path = tmp_path / "auth_legacy_contract.db"

    # 1. Synthetic ADMIN login via real /sales/login
    with open_authenticated_test_client(
        db_path,
        role="admin",
        centralized=False,
        trusted_dir=tmp_path,
    ) as admin_sess:
        assert admin_sess.user is not None
        assert admin_sess.user.role == "admin"
        assert admin_sess.session_token
        assert admin_sess.csrf_token
        assert admin_sess.runtime_config is None

        # Protected browser & admin-only route succeed
        dash_resp = admin_sess.client.get("/sales/dashboard")
        assert dash_resp.status_code == 200
        users_resp = admin_sess.client.get("/sales/users")
        assert users_resp.status_code == 200

        # Protected API route succeeds
        api_resp = admin_sess.client.get("/api/sales/conversations")
        assert api_resp.status_code == 200

        # CSRF enforcement: POST /sales/logout without CSRF token is rejected with 403
        no_csrf_resp = admin_sess.client.post("/sales/logout")
        assert no_csrf_resp.status_code == 403

        # Real logout with valid CSRF revokes session server-side
        saved_token = admin_sess.session_token
        logout_resp = admin_sess.logout()
        assert logout_resp.status_code == 303
        assert logout_resp.headers["location"] == "/sales/login"

        # Subsequent request without session is denied (303 browser / 401 API)
        assert admin_sess.client.get("/sales/dashboard").status_code == 303
        assert admin_sess.client.get("/api/sales/conversations").status_code == 401

        # Replaying revoked session cookie is rejected
        admin_sess.client.cookies.set(SESSION_COOKIE_NAME, saved_token)
        assert admin_sess.client.get("/sales/dashboard").status_code == 303
        assert admin_sess.client.get("/api/sales/conversations").status_code == 401

    # 2. Synthetic OPERATOR login against the same synthetic DB: allowed normal routes, blocked from admin routes
    with open_authenticated_test_client(
        db_path,
        role="operator",
        centralized=False,
        trusted_dir=tmp_path,
    ) as op_sess:
        assert op_sess.user is not None
        assert op_sess.user.role == "operator"
        assert op_sess.client.get("/sales/dashboard").status_code == 200
        assert op_sess.client.get("/api/sales/conversations").status_code == 200
        # Admin-only route denied with 403
        assert op_sess.client.get("/sales/users").status_code == 403


def test_unauthenticated_invalid_session_and_zero_user_fail_closed(tmp_path: Path) -> None:
    """Unauthenticated, tampered-cookie, and zero-user states fail closed on protected routes."""
    # 1. Zero users provisioned -> protected routes fail closed with 503
    zero_db = tmp_path / "zero_user_contract.db"
    with open_authenticated_test_client(
        zero_db,
        provision_user=False,
        login=False,
        centralized=False,
        trusted_dir=tmp_path,
    ) as zero_sess:
        assert zero_sess.user is None
        assert zero_sess.session_token is None
        assert zero_sess.client.get("/sales/dashboard").status_code == 503
        assert zero_sess.client.get("/api/sales/conversations").status_code == 503
        # Public /sales/login remains reachable
        assert zero_sess.client.get("/sales/login").status_code == 200

    # 2. Provisioned user but unauthenticated -> 303 browser, 401 API; invalid cookie rejected too
    unauth_db = tmp_path / "unauth_contract.db"
    with open_authenticated_test_client(
        unauth_db,
        provision_user=True,
        login=False,
        centralized=False,
        trusted_dir=tmp_path,
    ) as unauth_sess:
        assert unauth_sess.client.get("/sales/dashboard").status_code == 303
        assert unauth_sess.client.get("/api/sales/conversations").status_code == 401

        unauth_sess.client.cookies.set(SESSION_COOKIE_NAME, "forged_invalid_session_token_xyz")
        assert unauth_sess.client.get("/sales/dashboard").status_code == 303
        assert unauth_sess.client.get("/api/sales/conversations").status_code == 401


def test_explicit_centralized_app_compatibility_and_protected_root_enforcement(tmp_path: Path) -> None:
    """Helper supports explicit CENTRALIZED_OPERATIONAL FastAPI app and rejects protected roots."""
    synthetic_protected = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    central_db = tmp_path / "auth_centralized_contract.db"

    # Rejects protected DB target before touching SQLite
    with pytest.raises(PermissionError):
        with open_authenticated_test_client(
            synthetic_protected / "sales_outreach.db",
            role="admin",
            centralized=True,
            trusted_dir=tmp_path,
            protected_roots=[synthetic_protected],
        ):
            pass
    assert not (synthetic_protected / "sales_outreach.db").exists()

    # Admin on centralized app
    with open_authenticated_test_client(
        central_db,
        role="admin",
        centralized=True,
        trusted_dir=tmp_path,
        protected_roots=[synthetic_protected],
    ) as admin_sess:
        assert admin_sess.runtime_config is not None
        assert admin_sess.runtime_config.policy is ResolutionPolicy.CENTRALIZED_OPERATIONAL
        assert admin_sess.runtime_config.canonical_db_path == central_db.resolve()
        assert admin_sess.client.get("/sales/dashboard").status_code == 200
        assert admin_sess.client.get("/sales/users").status_code == 200
        assert admin_sess.client.get("/api/sales/conversations").status_code == 200
        assert admin_sess.logout().status_code == 303
        assert admin_sess.client.get("/api/sales/conversations").status_code == 401

    # Operator on centralized app
    with open_authenticated_test_client(
        central_db,
        role="operator",
        centralized=True,
        trusted_dir=tmp_path,
        protected_roots=[synthetic_protected],
    ) as op_sess:
        assert op_sess.runtime_config is not None
        assert op_sess.client.get("/sales/dashboard").status_code == 200
        assert op_sess.client.get("/sales/users").status_code == 403


def test_conftest_admin_client_fixture(admin_client) -> None:
    """Explicit opt-in admin_client fixture provides authenticated admin access."""
    assert admin_client.client.get("/sales/dashboard").status_code == 200
    assert admin_client.client.get("/sales/users").status_code == 200
    assert admin_client.client.get("/api/sales/conversations").status_code == 200


def test_conftest_operator_client_fixture(operator_client) -> None:
    """Explicit opt-in operator_client fixture allows operator routes and blocks admin routes."""
    assert operator_client.client.get("/sales/dashboard").status_code == 200
    assert operator_client.client.get("/sales/users").status_code == 403


def test_conftest_unauthenticated_client_fixture(unauthenticated_client) -> None:
    """Explicit opt-in unauthenticated_client fixture denies protected browser and API routes."""
    assert unauthenticated_client.client.get("/sales/dashboard").status_code == 303
    assert unauthenticated_client.client.get("/api/sales/conversations").status_code == 401


def test_conftest_centralized_admin_client_fixture(centralized_admin_client) -> None:
    """Explicit opt-in centralized_admin_client fixture runs against CENTRALIZED_OPERATIONAL runtime."""
    assert centralized_admin_client.runtime_config is not None
    assert centralized_admin_client.client.get("/sales/users").status_code == 200
    assert centralized_admin_client.client.get("/api/sales/conversations").status_code == 200


def test_conftest_centralized_operator_client_fixture(centralized_operator_client) -> None:
    """Explicit opt-in centralized_operator_client fixture enforces RBAC on CENTRALIZED_OPERATIONAL runtime."""
    assert centralized_operator_client.runtime_config is not None
    assert centralized_operator_client.client.get("/sales/dashboard").status_code == 200
    assert centralized_operator_client.client.get("/sales/users").status_code == 403
