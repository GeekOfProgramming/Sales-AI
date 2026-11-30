"""
tests/test_http_db_runtime_composition.py
DB-FINAL-B5B application-level HTTP runtime database composition tests.

Distinguishes:
1. Real FastAPI TestClient HTTP + lifespan tests against synthetic temporary SQLite DBs.
2. Real synthetic SQLite suppression integration tests through HTTP and service composition.
3. Controlled drift, singleton, protected-root, and HTTP-interface contract checks.

Zero operational database access, zero live LLM/Search/Crawl/IMAP/SMTP,
zero DPAPI access, and synthetic operator accounts only.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
from starlette.testclient import TestClient

import backend.main as main_mod
import backend.operator_auth as auth_mod
import backend.sales_analytics_api as analytics_mod
import backend.sales_inbox_api as inbox_mod
import backend.sales_ui.router as router_mod
from backend.db_path import BackendDbMode
from sales_engine.analytics import AnalyticsStore
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, MarketEvidence
from sales_engine.db_resolver import (
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    resolve_database_runtime_config,
)
from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge, SuppressionLookupError
from sales_engine.discovery_v2.db_path import DiscoveryDbMode
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.store import InboxStore
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore

SYNTH_JWT_SECRET = "synth-b5b-jwt-key-1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"


def _reset_process_singletons() -> None:
    auth_mod._auth_service = None
    auth_mod._auth_service_cache_meta = None
    main_mod._discovery_store_inst = None
    main_mod._discovery_registry_inst = None
    main_mod._discovery_classifier_inst = None
    main_mod._discovery_engine_inst = None
    main_mod._discovery_cache_key = None


def _seed_synthetic_primary_db(db_path: Path, *, with_users: bool = True) -> Path:
    """Create a complete synthetic temporary primary Sales DB with minimal schemas."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    CandidateStore(db_path=str(db_path))
    rev = ReviewStore(db_path=str(db_path))
    InboxStore(db_path=str(db_path))
    MailboxRepository(db_path=str(db_path), auto_migrate=True)
    OutboundQueueStore(db_path=str(db_path), auto_apply_schema=True)
    AnalyticsStore(db_path=str(db_path))
    auth_svc = auth_mod.OperatorAuthService(db_path=str(db_path))
    if with_users:
        auth_svc.create_user("synth_admin", "AdminPass!2026", role="admin", full_name="Synthetic Admin")
        auth_svc.create_user("synth_op", "OperPass!2026", role="operator", full_name="Synthetic Operator")

    supp = SuppressionStore(rev)
    supp.add_suppression(
        email="dnc@blocked-http.example",
        reason="opt_out",
        company_domain="blocked-http.example",
    )
    supp.add_suppression(
        email="onlyone@mixed-http.example",
        reason="opt_out",
        company_domain=None,
    )
    return db_path.resolve()


@pytest.fixture(autouse=True)
def _clean_singletons_and_env(monkeypatch: pytest.MonkeyPatch):
    _reset_process_singletons()
    monkeypatch.setenv("MAILBOX_PROVIDER", "mock")
    monkeypatch.setenv("PYBIM_SECRET_KEY", SYNTH_JWT_SECRET)
    for k in ("PYBIM_ADMIN_USER", "PYBIM_ADMIN_PASSWORD", "PYBIM_ALLOW_LEGACY_ADMIN"):
        monkeypatch.delenv(k, raising=False)
    yield
    _reset_process_singletons()


def _login_session(client: TestClient, username: str, password: str) -> None:
    """Authenticate through real HTTP GET/POST /sales/login with CSRF token."""
    r_get = client.get("/sales/login")
    assert r_get.status_code == 200
    csrf_cookie = client.cookies.get(router_mod.CSRF_COOKIE_NAME)
    assert csrf_cookie
    r_post = client.post(
        "/sales/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": csrf_cookie,
            "next": "/sales/dashboard",
        },
        follow_redirects=False,
    )
    assert r_post.status_code == 303
    assert client.cookies.get(auth_mod.SESSION_COOKIE_NAME)


# =============================================================================
# A. Application Startup, Lifespan & No-Lifespan Bypass Protection
# =============================================================================


def test_app_startup_validation_missing_db_conflicts_protected_roots_and_no_lifespan_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Centralized create_app validates startup before storage, blocks missing DBs, and denies no-lifespan requests."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    db_a = (tmp_path / "app_a.db").resolve()
    db_b = (tmp_path / "app_b.db").resolve()

    # 1. Existing unconfigured module-level app & create_app() remain legacy
    assert main_mod.app.state.db_runtime_spec is None
    assert main_mod.create_app().state.db_runtime_spec is None

    # 2. Non-CENTRALIZED_OPERATIONAL policy rejected at app construction
    with pytest.raises(ValueError):
        main_mod.create_app(db_mode=ResolutionPolicy.LEGACY_COMPATIBLE)
    with pytest.raises(ValueError):
        main_mod.create_app(db_path=db_a)  # explicit path requires centralized mode

    # 3. Conflicting env configuration fails closed during lifespan BEFORE creating DB
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    conflict_app = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run on conflict")):
        with pytest.raises(DatabaseConfigurationConflictError):
            with TestClient(conflict_app):
                pass
    assert not db_a.exists()

    # 4. Protected-root rejection fails BEFORE SQLite access
    op_db = fake_op_data / "sales_outreach.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(op_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(op_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(op_db))
    protected_app = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run on protected root")):
        with pytest.raises(ProtectedDatabasePathError):
            with TestClient(protected_app):
                pass

    # 5. Missing primary database fails closed at startup (never silently creates an empty DB)
    missing_db = (tmp_path / "missing_primary.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(missing_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(missing_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(missing_db))
    missing_app = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run for missing DB")):
        with pytest.raises(DatabaseResolutionError, match="does not exist"):
            with TestClient(missing_app):
                pass
    assert not missing_db.exists()
    assert missing_app.state.db_runtime_started is False

    # 6. Requests against an app whose lifespan did NOT run (or failed) are denied with generic 503 (never legacy!)
    client_no_lifespan = TestClient(missing_app)
    resp_no_life = client_no_lifespan.get("/health")
    assert resp_no_life.status_code == 503
    assert str(missing_db) not in resp_no_life.text
    assert "not initialized" in resp_no_life.json()["detail"].lower()

    resp_protected_no_life = client_no_lifespan.get("/api/sales/drafts")
    assert resp_protected_no_life.status_code == 503


# =============================================================================
# B. Zero-User Bootstrap Denial, Real Login, Role Separation & Logout
# =============================================================================


def test_http_centralized_auth_zero_user_denial_login_roles_and_jwt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real TestClient HTTP flows prove centralized auth, zero-user denial, roles, CSRF, and JWT login."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()

    # 1. Zero-user DB denies protected routes with 503 while preserving public /health and /sales/login
    zero_db = _seed_synthetic_primary_db(tmp_path / "zero_users.db", with_users=False)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(zero_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(zero_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(zero_db))

    zero_app = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch.object(main_mod, "SalesLLMClient", return_value=MagicMock(is_healthy=MagicMock(return_value=False))):
        with TestClient(zero_app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/sales/login").status_code == 200
            r_denied = client.get("/api/sales/drafts")
            assert r_denied.status_code == 503
            assert "not initialized" in r_denied.json()["detail"].lower()

    # 2. Provisioned DB supports login, session validation, admin/operator role separation, JWT, and logout
    _reset_process_singletons()
    auth_db = _seed_synthetic_primary_db(tmp_path / "provisioned_auth.db", with_users=True)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(auth_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(auth_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(auth_db))

    app_inst = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch.object(main_mod, "SalesLLMClient", return_value=MagicMock(is_healthy=MagicMock(return_value=False))):
        with TestClient(app_inst) as client:
            # Unauthenticated API -> 401; browser GET -> 303 redirect to /sales/login
            assert client.get("/api/sales/drafts").status_code == 401
            r_html = client.get("/sales/users", headers={"accept": "text/html"}, follow_redirects=False)
            assert r_html.status_code == 303
            assert "/sales/login" in r_html.headers["location"]

            # Invalid session cookie rejected
            client.cookies.set(auth_mod.SESSION_COOKIE_NAME, "bogus-invalid-session-token")
            assert client.get("/api/sales/drafts").status_code == 401
            client.cookies.clear()

            # Admin JWT login via /api/auth/login succeeds against centralized DB; operator cannot obtain admin JWT
            r_jwt_op = client.post(
                "/api/auth/login",
                json={"username": "synth_op", "password": "OperPass!2026"},
            )
            assert r_jwt_op.status_code == 401
            r_jwt_admin = client.post(
                "/api/auth/login",
                json={"username": "synth_admin", "password": "AdminPass!2026"},
            )
            assert r_jwt_admin.status_code == 200
            assert r_jwt_admin.json()["role"] == "admin"

            # Operator login succeeds for protected routes but gets 403 on admin-only /sales/users
            _login_session(client, "synth_op", "OperPass!2026")
            assert client.get("/api/sales/drafts").status_code == 200
            assert client.get("/sales/users").status_code == 403

            # Logout revokes session
            csrf_tok = client.cookies.get(router_mod.CSRF_COOKIE_NAME)
            r_out = client.post("/sales/logout", data={"csrf_token": csrf_tok}, follow_redirects=False)
            assert r_out.status_code == 303
            assert client.get("/api/sales/drafts").status_code == 401

            # Admin login accesses admin-only /sales/users (via centralized require_authenticated_operator override)
            _login_session(client, "synth_admin", "AdminPass!2026")
            r_users = client.get("/sales/users")
            assert r_users.status_code == 200
            assert "synth_admin" in r_users.text


# =============================================================================
# C. Unified Canonical DB Identity Across All 6 HTTP Domains + Drift Detection
# =============================================================================


def test_http_all_six_service_domains_share_canonical_db_and_fail_closed_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real authenticated HTTP requests across Discovery, Console, Inbox, Analytics, Sending, and Mail-Ops use one DB."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    primary_db = _seed_synthetic_primary_db(tmp_path / "unified_http.db", with_users=True)
    drift_db = (tmp_path / "drifted_other.db").resolve()

    # Seed one synthetic candidate for Discovery/Mail-Ops verification
    cs = CandidateStore(db_path=str(primary_db))
    cs.save_candidate(
        CandidateCompany(
            candidate_id="cand_http_eligible",
            company_name="Unified Eligible S.p.A.",
            company_domain="eligible-http.example",
            canonical_domain="eligible-http.example",
            employee_size_hint="300+",
            project_scale_hint="rail infrastructure",
            company_types=["general_contractor"],
        )
    )
    cs.save_candidate(
        CandidateCompany(
            candidate_id="cand_http_blocked",
            company_name="Blocked HTTP Corp",
            company_domain="blocked-http.example",
            canonical_domain="blocked-http.example",
            employee_size_hint="300+",
            project_scale_hint="rail infrastructure",
            company_types=["general_contractor"],
        )
    )
    cs.save_candidate(
        CandidateCompany(
            candidate_id="cand_http_mixed",
            company_name="Mixed EmailOnly Corp",
            company_domain="mixed-http.example",
            canonical_domain="mixed-http.example",
            employee_size_hint="300+",
            project_scale_hint="rail infrastructure",
            company_types=["general_contractor"],
        )
    )

    monkeypatch.setenv("SALES_OUTREACH_DB", str(primary_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(primary_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(primary_db))

    cfg = resolve_database_runtime_config(
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    app_inst = main_mod.create_app(db_runtime_config=cfg)

    with patch.object(main_mod, "SalesLLMClient", return_value=MagicMock(is_healthy=MagicMock(return_value=False))):
        with TestClient(app_inst) as client:
            _login_session(client, "synth_admin", "AdminPass!2026")

            # 1. Sending HTTP route
            r_send = client.get("/api/sales/drafts")
            assert r_send.status_code == 200

            # 2. Inbox HTTP route
            r_inbox = client.get("/api/sales/conversations")
            assert r_inbox.status_code == 200
            assert client.get("/api/sales/inbox/status").status_code == 200

            # 3. Analytics HTTP route
            r_analytics = client.get("/api/sales/analytics/overview")
            assert r_analytics.status_code == 200

            # 4. Console HTTP route
            r_console = client.get("/sales/settings")
            assert r_console.status_code == 200

            # 5. Mail-Ops HTTP routes (direct SQLite + MailboxRepository + OutboundQueueStore)
            r_mops_search = client.get("/sales/api/candidates/search?q=Unified")
            assert r_mops_search.status_code == 200
            assert any(item["candidate_id"] == "cand_http_eligible" for item in r_mops_search.json()["candidates"])
            r_mops_drafts = client.get("/sales/mail-operations/drafts")
            assert r_mops_drafts.status_code == 200

            # 6. Discovery HTTP route + REAL suppression through HTTP qualification!
            r_disc_blocked = client.post("/api/sales/candidates/cand_http_blocked/qualify")
            assert r_disc_blocked.status_code == 200
            blocked_payload = r_disc_blocked.json()
            assert blocked_payload["outcome"] == "suppressed"
            assert blocked_payload["cold_outreach_allowed"] is False

            r_disc_eligible = client.post("/api/sales/candidates/cand_http_eligible/qualify")
            assert r_disc_eligible.status_code == 200
            assert r_disc_eligible.json()["outcome"] != "suppressed"

            # Verify direct service factories with runtime_config resolve exact same canonical DB path
            disc_store, disc_reg, disc_clf, _ = main_mod.get_discovery_services(runtime_config=cfg)
            send_store, _, _, _, _ = main_mod.get_sending_services(runtime_config=cfg)
            inbox_svcs = inbox_mod.get_inbox_services(runtime_config=cfg)
            analytics_svcs = analytics_mod.get_analytics_services(runtime_config=cfg)
            console_svcs = router_mod.get_console_services(runtime_config=cfg)
            mail_ops_svcs = router_mod._get_mail_ops_services(runtime_config=cfg, include_queue_store=True)

            all_paths = {
                Path(auth_mod.get_auth_service(
                    db_path=cfg.db_path_str,
                    db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                    protected_roots=cfg.protected_roots,
                ).db_path).resolve(),
                Path(disc_store.db_path).resolve(),
                Path(disc_reg.db_path).resolve(),
                Path(disc_clf.suppression_store.db_path).resolve(),
                Path(send_store.db_path).resolve(),
                Path(inbox_svcs["inbox_store"].db_path).resolve(),
                Path(analytics_svcs["store"].db_path).resolve(),
                Path(console_svcs["cand_store"].db_path).resolve(),
                Path(console_svcs["registry"].db_path).resolve(),
                Path(console_svcs["classifier"].suppression_store.db_path).resolve(),
                Path(mail_ops_svcs["repo"].db_path).resolve(),
                Path(mail_ops_svcs["queue_store"].db_path).resolve(),
            }
            assert all_paths == {primary_db}
            # Confirm centralized Phase9AuthorityBridge propagated fail-closed semantics
            assert disc_clf.suppression_store._is_centralized is True
            assert console_svcs["classifier"].suppression_store._is_centralized is True

            # 7. Equivalent path spelling in env remains accepted
            alt_spelling = str(primary_db).replace("\\", "/")
            if os.name == "nt":
                alt_spelling = alt_spelling.lower()
            monkeypatch.setenv("SALESAI_DB_PATH", alt_spelling)
            assert client.get("/api/sales/drafts").status_code == 200

            # 8. Runtime env drift -> generic 503 with ZERO path/env leaks and ZERO route side effects
            monkeypatch.setenv("SALES_OUTREACH_DB", str(drift_db))
            with patch.object(main_mod, "get_sending_services", side_effect=AssertionError("handler must not execute on drift")):
                r_drift = client.get("/api/sales/drafts")
            assert r_drift.status_code == 503
            body_text = r_drift.text
            assert str(drift_db) not in body_text
            assert str(primary_db) not in body_text
            assert "SALES_OUTREACH_DB" not in body_text
            assert r_drift.json() == {"detail": "Service database configuration is unavailable."}

            # Restoring consistent env restores normal serving
            monkeypatch.setenv("SALES_OUTREACH_DB", str(primary_db))
            monkeypatch.setenv("SALESAI_DB_PATH", str(primary_db))
            assert client.get("/api/sales/drafts").status_code == 200

        # Lifespan shutdown cleared db_runtime_started
        assert app_inst.state.db_runtime_started is False


# =============================================================================
# D. Centralized Suppression Fail-Closed Safety (Missing DB, Missing Table, Corrupt)
# =============================================================================


def test_centralized_suppression_fail_closed_on_missing_db_schema_corrupt_and_injected_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under centralized mode, missing DB/table, incompatible schema, corrupt DB, and store errors fail closed."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    for k in ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"):
        monkeypatch.delenv(k, raising=False)

    # 1. Missing database file fails closed on lookup WITHOUT creating the file
    missing_db = (tmp_path / "missing_supp_dir" / "absent.db").resolve()
    bridge_missing = Phase9AuthorityBridge(
        db_path=missing_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert not missing_db.exists()
    with pytest.raises(SuppressionLookupError, match="does not exist"):
        bridge_missing.is_domain_suppressed("any.example")
    with pytest.raises(SuppressionLookupError, match="does not exist"):
        bridge_missing.is_email_suppressed("user@any.example")
    assert not missing_db.exists()
    assert not missing_db.parent.exists()

    # 2. Missing suppression_list table fails closed without creating tables
    no_table_db = (tmp_path / "no_supp_table.db").resolve()
    con = sqlite3.connect(str(no_table_db))
    con.execute("CREATE TABLE t (id INT);")
    con.commit()
    con.close()
    bridge_no_tbl = Phase9AuthorityBridge(
        db_path=no_table_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError, match="missing"):
        bridge_no_tbl.is_domain_suppressed("any.example")

    # 3. Incompatible schema fails closed
    bad_schema_db = (tmp_path / "bad_supp_schema.db").resolve()
    con2 = sqlite3.connect(str(bad_schema_db))
    con2.execute("CREATE TABLE suppression_list (id INT);")
    con2.commit()
    con2.close()
    bridge_bad = Phase9AuthorityBridge(
        db_path=bad_schema_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError, match="Incompatible"):
        bridge_bad.is_domain_suppressed("any.example")

    # 4. Corrupt database fails closed
    corrupt_db = (tmp_path / "corrupt_centralized.db").resolve()
    corrupt_db.write_bytes(b"corrupt sqlite bytes")
    bridge_corrupt = Phase9AuthorityBridge(
        db_path=corrupt_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError):
        bridge_corrupt.is_domain_suppressed("any.example")

    # 5. Failing injected suppression store fails closed under centralized mode
    failing_store = MagicMock()
    failing_store.db_path = no_table_db
    failing_store.store = None
    del failing_store._get_connection
    failing_store.is_domain_suppressed.side_effect = RuntimeError("store I/O failure")
    bridge_fail_store = Phase9AuthorityBridge(
        suppression_store=failing_store,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError):
        bridge_fail_store.is_domain_suppressed("any.example")

    # 6. Through real HTTP qualification endpoint: missing suppression_list returns generic 503 (never qualifies!)
    broken_http_db = _seed_synthetic_primary_db(tmp_path / "http_dropped_supp.db", with_users=True)
    cs = CandidateStore(db_path=str(broken_http_db))
    cs.save_candidate(
        CandidateCompany(
            candidate_id="cand_fail_closed",
            company_name="Should Fail Closed Corp",
            company_domain="blocked-http.example",
            canonical_domain="blocked-http.example",
        )
    )
    # Drop suppression_list to simulate broken suppression storage
    con_drop = sqlite3.connect(str(broken_http_db))
    con_drop.execute("DROP TABLE suppression_list;")
    con_drop.commit()
    con_drop.close()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(broken_http_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(broken_http_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(broken_http_db))
    broken_app = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch.object(main_mod, "SalesLLMClient", return_value=MagicMock(is_healthy=MagicMock(return_value=False))):
        with TestClient(broken_app) as client:
            _login_session(client, "synth_admin", "AdminPass!2026")
            r_qual = client.post("/api/sales/candidates/cand_fail_closed/qualify")
            assert r_qual.status_code == 503
            assert str(broken_http_db) not in r_qual.text
            assert "suppression" in r_qual.json()["detail"].lower()


# =============================================================================
# E. HTTP Interface Compatibility (Zero Public Exposure of Internal DB Params)
# =============================================================================


def test_http_routes_expose_no_internal_db_runtime_parameters() -> None:
    """No route on default app or create_app exposes db_path, db_mode, protected_roots, or runtime_config."""
    forbidden = {"db_path", "db_mode", "protected_roots", "runtime_config"}
    created = main_mod.create_app()
    for app_instance in (main_mod.app, created):
        for route in app_instance.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue
            params = set(inspect.signature(endpoint).parameters.keys())
            leaked = params & forbidden
            assert not leaked, f"Route {getattr(route, 'path', endpoint)} exposes {leaked}"

    # Verify structural parity between default app and create_app() (routes, methods, mounts, middleware, isolation)
    def _route_sig(app_obj):
        return sorted(
            (str(getattr(r, "path", "") or ""), tuple(sorted(getattr(r, "methods", ()) or ())), type(r).__name__)
            for r in app_obj.routes
        )

    assert _route_sig(created) == _route_sig(main_mod.app)
    assert len(created.user_middleware) == len(main_mod.app.user_middleware)
    # Dependency overrides on created app must not leak onto module-level default app
    assert created.dependency_overrides != main_mod.app.dependency_overrides
    assert auth_mod.require_authenticated_operator not in main_mod.app.dependency_overrides


def test_http_centralized_admin_auth_contract_and_jwt_session_separation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Centralized /api/auth/login preserves full ARCH-01C contract (disabled, collision, legacy opt-in, JWT != session)."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    auth_db = _seed_synthetic_primary_db(tmp_path / "arch01c_centralized.db", with_users=True)
    # Add a disabled admin account to verify disabled rejection
    svc_seed = auth_mod.OperatorAuthService(db_path=str(auth_db))
    svc_seed.create_user("disabled_admin", "DisabledPass!2026", role="admin", full_name="Disabled Admin")
    svc_seed.set_user_active("disabled_admin", is_active=False)

    monkeypatch.setenv("SALES_OUTREACH_DB", str(auth_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(auth_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(auth_db))

    app_inst = main_mod.create_app(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with patch.object(main_mod, "SalesLLMClient", return_value=MagicMock(is_healthy=MagicMock(return_value=False))):
        with TestClient(app_inst) as client:
            # 1. Disabled DB admin rejected
            r_dis = client.post(
                "/api/auth/login",
                json={"username": "disabled_admin", "password": "DisabledPass!2026"},
            )
            assert r_dis.status_code == 401

            # 2. Username collision: DB operator 'synth_op' MUST NOT fall through to legacy env admin!
            monkeypatch.setenv("PYBIM_ALLOW_LEGACY_ADMIN", "true")
            monkeypatch.setenv("PYBIM_ADMIN_USER", "synth_op")
            monkeypatch.setenv("PYBIM_ADMIN_PASSWORD", "LegacyStrongPass!2026#99")
            r_coll = client.post(
                "/api/auth/login",
                json={"username": "synth_op", "password": "LegacyStrongPass!2026#99"},
            )
            assert r_coll.status_code == 401

            # 3. Non-colliding explicit legacy opt-in with strong password succeeds; insecure default rejected
            monkeypatch.setenv("PYBIM_ADMIN_USER", "legacy_env_admin")
            r_leg_ok = client.post(
                "/api/auth/login",
                json={"username": "legacy_env_admin", "password": "LegacyStrongPass!2026#99"},
            )
            assert r_leg_ok.status_code == 200

            monkeypatch.setenv("PYBIM_ADMIN_PASSWORD", "admin123")
            r_leg_weak = client.post(
                "/api/auth/login",
                json={"username": "legacy_env_admin", "password": "admin123"},
            )
            assert r_leg_weak.status_code == 401
            monkeypatch.delenv("PYBIM_ALLOW_LEGACY_ADMIN", raising=False)

            # 4. Valid DB admin JWT MUST NOT substitute for an operator session on protected routes
            r_jwt = client.post(
                "/api/auth/login",
                json={"username": "synth_admin", "password": "AdminPass!2026"},
            )
            assert r_jwt.status_code == 200
            jwt_token = r_jwt.json()["access_token"]
            r_sub = client.get(
                "/api/sales/drafts",
                headers={"Authorization": f"Bearer {jwt_token}"},
            )
            assert r_sub.status_code == 401

            # 5. Missing PYBIM_SECRET_KEY fails closed on JWT issuance
            monkeypatch.delenv("PYBIM_SECRET_KEY", raising=False)
            r_nosig = client.post(
                "/api/auth/login",
                json={"username": "synth_admin", "password": "AdminPass!2026"},
            )
            assert r_nosig.status_code == 503
