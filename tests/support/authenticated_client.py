"""
tests/support/authenticated_client.py
Reusable, test-only authenticated FastAPI TestClient helpers for QA-01A+.

Guarantees:
- Operates exclusively against approved temporary SQLite databases (never operational DBs).
- Uses real OperatorAuthService password hashing, real `/sales/login` + `/sales/logout`,
  real `sales_session` cookie validation, and real `sales_csrf_token` CSRF checks.
- NEVER bypasses authentication middleware, NEVER sets `request.state.current_user`,
  and NEVER overrides production authorization dependencies.
- Supports both legacy-default FastAPI apps and explicit centralized `DatabaseRuntimeConfig`
  FastAPI apps (`backend.main.create_app(db_runtime_config=...)`).
- Preserves full FastAPI lifespan startup/shutdown via `with TestClient(...)`.
- Cleanly saves and restores test-process auth/discovery singletons on exit without
  weakening production singleton mode guards (use `run_isolated_subprocess` when
  incompatible runtime identities must run in separate processes).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator, Optional, Sequence, Union

from starlette.testclient import TestClient

import backend.main as main_mod
import backend.operator_auth as operator_auth_mod
from backend.operator_auth import OperatorAuthService, OperatorUser, SESSION_COOKIE_NAME
from backend.sales_ui.router import CSRF_COOKIE_NAME
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.db_resolver import ResolutionPolicy
from sales_engine.db_runtime import DatabaseRuntimeConfig, resolve_database_runtime_config
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.sending.review_store import ReviewStore
from tests.support.isolated_subprocess import (
    _check_not_operational,
    _is_strictly_within,
    _validate_and_normalize_fs_path,
    _validate_trusted_dir,
)

# Test-only synthetic credentials (never real operator accounts)
SYNTHETIC_ADMIN_USERNAME = "qa_admin"
SYNTHETIC_ADMIN_PASSWORD = "QaAdmin!Synthetic2026"
SYNTHETIC_OPERATOR_USERNAME = "qa_operator"
SYNTHETIC_OPERATOR_PASSWORD = "QaOperator!Synthetic2026"


def _validate_synthetic_db_path(
    db_path: Union[str, os.PathLike[str]],
    *,
    trusted_dir: Optional[Union[str, os.PathLike[str]]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> Path:
    resolved_target, norm_target = _validate_and_normalize_fs_path(
        db_path,
        label="synthetic_db_path",
    )
    if resolved_target.exists() and resolved_target.is_dir():
        raise ValueError(f"synthetic_db_path points to a directory: '{resolved_target}'")
    _check_not_operational(
        norm_target,
        label="synthetic_db_path",
        extra_protected_roots=protected_roots,
    )
    boundary = trusted_dir if trusted_dir is not None else tempfile.gettempdir()
    _, norm_boundary = _validate_trusted_dir(boundary, label="trusted_dir")
    if not _is_strictly_within(norm_target, norm_boundary):
        raise PermissionError(
            f"CRITICAL QA ISOLATION FAILURE: synthetic_db_path '{resolved_target}' "
            f"escapes approved temporary boundary '{norm_boundary}'"
        )
    return resolved_target


def initialize_synthetic_sales_db(
    db_path: Union[str, os.PathLike[str]],
    *,
    trusted_dir: Optional[Union[str, os.PathLike[str]]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> Path:
    """
    Create and initialize a fresh synthetic SQLite database with core SalesAI schemas
    (CandidateStore, ReviewStore, MailboxRepository, OperatorAuthService) inside an
    approved temporary directory.
    """
    resolved = _validate_synthetic_db_path(
        db_path,
        trusted_dir=trusted_dir,
        protected_roots=protected_roots,
    )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    CandidateStore(db_path=str(resolved))
    ReviewStore(db_path=str(resolved))
    MailboxRepository(db_path=resolved, auto_migrate=True)
    OperatorAuthService(db_path=str(resolved))
    return resolved


def provision_synthetic_user(
    db_path: Union[str, os.PathLike[str]],
    *,
    username: str,
    password: str,
    role: str = "operator",
    full_name: Optional[str] = None,
    trusted_dir: Optional[Union[str, os.PathLike[str]]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> OperatorUser:
    """
    Provision or retrieve a synthetic operator/admin account in a temporary SQLite DB
    using real `OperatorAuthService` password hashing.
    """
    resolved = _validate_synthetic_db_path(
        db_path,
        trusted_dir=trusted_dir,
        protected_roots=protected_roots,
    )
    svc = OperatorAuthService(db_path=str(resolved))
    existing = svc.get_user_by_username(username)
    if existing is not None:
        return existing
    return svc.create_user(
        username=username,
        password=password,
        role=role,
        full_name=full_name or f"QA {role.title()}",
    )


@dataclass
class AuthenticatedTestSession:
    """
    Active FastAPI TestClient session backed by a synthetic temporary SQLite database.

    When authenticated, holds a real `sales_session` cookie issued by `POST /sales/login`
    and a real `sales_csrf_token` cookie on `self.client.cookies`.
    """

    client: TestClient
    db_path: Path
    user: Optional[OperatorUser]
    role: Optional[str]
    csrf_token: str
    session_token: Optional[str]
    auth_service: OperatorAuthService
    runtime_config: Optional[DatabaseRuntimeConfig]
    app: Any

    def csrf_headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = {"x-csrf-token": self.csrf_token}
        if extra:
            headers.update(extra)
        return headers

    def csrf_form(self, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        data: dict[str, Any] = {"csrf_token": self.csrf_token}
        if extra:
            data.update(extra)
        return data

    def logout(self) -> Any:
        """
        Execute real `POST /sales/logout` with valid CSRF token, revoking the active
        server-side session and clearing `sales_session` on the client.
        """
        resp = self.client.post(
            "/sales/logout",
            data=self.csrf_form(),
            headers=self.csrf_headers(),
        )
        self.session_token = None
        return resp


def _snapshot_process_singletons() -> dict[str, Any]:
    return {
        "auth_service": operator_auth_mod._auth_service,
        "auth_meta": operator_auth_mod._auth_service_cache_meta,
        "disc_store": main_mod._discovery_store_inst,
        "disc_registry": main_mod._discovery_registry_inst,
        "disc_classifier": main_mod._discovery_classifier_inst,
        "disc_engine": main_mod._discovery_engine_inst,
        "disc_cache_key": main_mod._discovery_cache_key,
        "active_http_runtime": main_mod._ACTIVE_HTTP_DB_RUNTIME.get(),
        "env_outreach": os.environ.get("SALES_OUTREACH_DB"),
        "env_db": os.environ.get("SALESAI_DB_PATH"),
        "env_cand": os.environ.get("SALESAI_CANDIDATES_DB"),
    }


def _restore_process_singletons(snap: dict[str, Any]) -> None:
    operator_auth_mod._auth_service = snap["auth_service"]
    operator_auth_mod._auth_service_cache_meta = snap["auth_meta"]
    with operator_auth_mod._LOGIN_ATTEMPTS_LOCK:
        operator_auth_mod._LOGIN_ATTEMPTS.clear()

    main_mod._discovery_store_inst = snap["disc_store"]
    main_mod._discovery_registry_inst = snap["disc_registry"]
    main_mod._discovery_classifier_inst = snap["disc_classifier"]
    main_mod._discovery_engine_inst = snap["disc_engine"]
    main_mod._discovery_cache_key = snap["disc_cache_key"]
    main_mod._ACTIVE_HTTP_DB_RUNTIME.set(snap["active_http_runtime"])

    for env_key, snap_key in (
        ("SALES_OUTREACH_DB", "env_outreach"),
        ("SALESAI_DB_PATH", "env_db"),
        ("SALESAI_CANDIDATES_DB", "env_cand"),
    ):
        prev = snap[snap_key]
        if prev is None:
            os.environ.pop(env_key, None)
        else:
            os.environ[env_key] = prev


@contextmanager
def open_authenticated_test_client(
    db_path: Union[str, os.PathLike[str]],
    *,
    role: Optional[str] = "admin",
    username: Optional[str] = None,
    password: Optional[str] = None,
    full_name: Optional[str] = None,
    centralized: bool = False,
    provision_user: bool = True,
    login: bool = True,
    follow_redirects: bool = False,
    trusted_dir: Optional[Union[str, os.PathLike[str]]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> Iterator[AuthenticatedTestSession]:
    """
    Context manager yielding an `AuthenticatedTestSession` backed by a real FastAPI
    app instance (`create_app`), real lifespan context, real synthetic SQLite DB,
    and real `/sales/login` cookie + CSRF authentication.

    Modes:
    - `role="admin"`, `login=True`: provisions synthetic admin and logs in via `/sales/login`.
    - `role="operator"`, `login=True`: provisions synthetic operator (and default admin so
      DB has realistic bootstrap state) and logs in as operator via `/sales/login`.
    - `login=False`, `provision_user=True`: provisions synthetic admin account so protected
      routes enforce 303/401 unauthenticated denial (for negative unauthenticated tests).
    - `login=False`, `provision_user=False`: leaves zero operator accounts so protected
      routes enforce 503 fail-closed zero-user bootstrap denial.
    - `centralized=True`: composes an isolated `create_app(db_runtime_config=...)` with
      `ResolutionPolicy.CENTRALIZED_OPERATIONAL` and explicit `protected_roots`.
    """
    resolved_db = initialize_synthetic_sales_db(
        db_path,
        trusted_dir=trusted_dir,
        protected_roots=protected_roots,
    )

    eff_role = role or "admin"
    if eff_role not in ("admin", "operator"):
        raise ValueError(f"role must be 'admin' or 'operator', got {eff_role!r}")

    eff_username = username or (
        SYNTHETIC_ADMIN_USERNAME if eff_role == "admin" else SYNTHETIC_OPERATOR_USERNAME
    )
    eff_password = password or (
        SYNTHETIC_ADMIN_PASSWORD if eff_role == "admin" else SYNTHETIC_OPERATOR_PASSWORD
    )

    user: Optional[OperatorUser] = None
    if provision_user:
        if eff_role == "operator":
            # Ensure a primary admin exists alongside operator account
            provision_synthetic_user(
                resolved_db,
                username=SYNTHETIC_ADMIN_USERNAME,
                password=SYNTHETIC_ADMIN_PASSWORD,
                role="admin",
                full_name="QA Admin",
                trusted_dir=trusted_dir,
                protected_roots=protected_roots,
            )
        user = provision_synthetic_user(
            resolved_db,
            username=eff_username,
            password=eff_password,
            role=eff_role,
            full_name=full_name,
            trusted_dir=trusted_dir,
            protected_roots=protected_roots,
        )

    snap = _snapshot_process_singletons()
    try:
        operator_auth_mod._auth_service = None
        operator_auth_mod._auth_service_cache_meta = None
        with operator_auth_mod._LOGIN_ATTEMPTS_LOCK:
            operator_auth_mod._LOGIN_ATTEMPTS.clear()

        main_mod._discovery_store_inst = None
        main_mod._discovery_registry_inst = None
        main_mod._discovery_classifier_inst = None
        main_mod._discovery_engine_inst = None
        main_mod._discovery_cache_key = None

        db_str = str(resolved_db)
        os.environ["SALES_OUTREACH_DB"] = db_str
        os.environ["SALESAI_DB_PATH"] = db_str
        os.environ["SALESAI_CANDIDATES_DB"] = db_str

        runtime_cfg: Optional[DatabaseRuntimeConfig] = None
        if centralized:
            runtime_cfg = resolve_database_runtime_config(
                db_path=resolved_db,
                policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                env={
                    "SALES_OUTREACH_DB": db_str,
                    "SALESAI_DB_PATH": db_str,
                    "SALESAI_CANDIDATES_DB": db_str,
                },
                protected_roots=protected_roots,
            )
            app_instance = main_mod.create_app(db_runtime_config=runtime_cfg)
        else:
            app_instance = main_mod.create_app()

        auth_service = OperatorAuthService(db_path=db_str)

        with TestClient(app_instance, follow_redirects=follow_redirects) as client:
            try:
                # Prime real CSRF cookie via GET /sales/login (never bypassing CSRF)
                login_page_resp = client.get("/sales/login")
                if login_page_resp.status_code != 200:
                    raise RuntimeError(
                        f"Expected 200 from GET /sales/login, got {login_page_resp.status_code}"
                    )
                csrf_token = client.cookies.get(CSRF_COOKIE_NAME)
                if not csrf_token:
                    raise RuntimeError("GET /sales/login did not set sales_csrf_token cookie")

                session_token: Optional[str] = None
                if login:
                    if not provision_user:
                        raise ValueError("login=True requires provision_user=True")
                    post_resp = client.post(
                        "/sales/login",
                        data={
                            "username": eff_username,
                            "password": eff_password,
                            "csrf_token": csrf_token,
                            "next": "/sales/dashboard",
                        },
                        headers={"x-csrf-token": csrf_token},
                    )
                    if post_resp.status_code != 303:
                        raise RuntimeError(
                            f"Synthetic login failed for '{eff_username}' ({eff_role}): "
                            f"status={post_resp.status_code}"
                        )
                    session_token = client.cookies.get(SESSION_COOKIE_NAME)
                    if not session_token:
                        raise RuntimeError("POST /sales/login succeeded without issuing sales_session cookie")

                yield AuthenticatedTestSession(
                    client=client,
                    db_path=resolved_db,
                    user=user if login else None,
                    role=eff_role if login else None,
                    csrf_token=csrf_token,
                    session_token=session_token,
                    auth_service=auth_service,
                    runtime_config=runtime_cfg,
                    app=app_instance,
                )
            finally:
                app_instance.dependency_overrides.clear()
    finally:
        _restore_process_singletons(snap)
