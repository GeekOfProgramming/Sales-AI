#!/usr/bin/env python3
"""
Sales-AI Interactive Local Account Setup & Administration CLI (SEC-01).

Usage:
    python scripts/setup_operators.py [init-admin | create-user | list-users | deactivate-user]
"""

from __future__ import annotations

import getpass
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Optional, Tuple, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.db_path import BackendDbMode
from backend.operator_auth import get_auth_service, OperatorUser
from sales_engine.db_resolver import ResolutionPolicy
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    DatabaseRuntimeConfig,
    DatabaseRuntimeConfigHolder,
)


def _resolve_auth_backend_mode(
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]],
) -> Optional[BackendDbMode]:
    if db_mode is None:
        return None
    if isinstance(db_mode, BackendDbMode):
        return db_mode
    if isinstance(db_mode, ResolutionPolicy):
        mapping = {
            ResolutionPolicy.CENTRALIZED_OPERATIONAL: BackendDbMode.CENTRALIZED_OPERATIONAL,
            ResolutionPolicy.STRICT_EXPLICIT: BackendDbMode.CENTRALIZED_STRICT,
            ResolutionPolicy.LEGACY_COMPATIBLE: BackendDbMode.CENTRALIZED_LEGACY,
        }
        if db_mode not in mapping:
            raise ValueError(f"Unsupported ResolutionPolicy for operator setup: {db_mode!r}")
        return mapping[db_mode]
    raise TypeError(
        f"db_mode must be a ResolutionPolicy, BackendDbMode, or None, not {type(db_mode).__name__}"
    )


def _validate_setup_runtime_config(
    runtime_config: DatabaseRuntimeConfig,
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> Tuple[str, Optional[Tuple[Union[str, os.PathLike[str]], ...]]]:
    if not isinstance(runtime_config, DatabaseRuntimeConfig):
        raise TypeError(
            f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(runtime_config).__name__}"
        )
    if db_mode is not None:
        backend_mode = _resolve_auth_backend_mode(db_mode)
        if backend_mode is not BackendDbMode.CENTRALIZED_OPERATIONAL:
            raise DatabaseConfigurationDriftError(
                f"Operator setup db_mode {db_mode!r} conflicts with active centralized runtime_config."
            )
    runtime_config.validate_consistency(
        db_path=db_path,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=protected_roots,
    )
    merged_roots = tuple(runtime_config.protected_roots) + (
        tuple(protected_roots) if protected_roots is not None else ()
    )
    return runtime_config.db_path_str, (merged_roots or None)


def get_setup_auth_service(
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """
    Obtain OperatorAuthService through backend.operator_auth.get_auth_service
    preserving existing singleton mode and cache guards.
    """
    if runtime_config is not None:
        canonical_db, effective_roots = _validate_setup_runtime_config(
            runtime_config,
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
        )
        return get_auth_service(
            db_path=canonical_db,
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=effective_roots,
        )
    backend_mode = _resolve_auth_backend_mode(db_mode)
    return get_auth_service(
        db_path=db_path,
        db_mode=backend_mode,
        protected_roots=protected_roots,
    )


def prompt_password(prompt_text: str = "Enter password: ") -> str:
    """Prompts securely for password without echo."""
    while True:
        p1 = getpass.getpass(prompt_text)
        if not p1 or len(p1) < 8:
            print("[ERROR] Password must be at least 8 characters long.")
            continue
        p2 = getpass.getpass("Confirm password: ")
        if p1 != p2:
            print("[ERROR] Passwords do not match. Please try again.")
            continue
        return p1


def cmd_init_admin(
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """Initializes the primary administrator account if no users exist."""
    svc = get_setup_auth_service(
        db_path=db_path,
        db_mode=db_mode,
        protected_roots=protected_roots,
        runtime_config=runtime_config,
    )
    count = svc.get_user_count()
    if count > 0:
        print(f"[INFO] System already has {count} user account(s) registered.")
        print("To create additional accounts, run: python scripts/setup_operators.py create-user")
        return 0

    print("=" * 70)
    print("Sales-AI Initial Administrator Account Setup (SEC-01)")
    print("=" * 70)
    print("Create the primary administrator account for this Sales-AI instance.")
    print("This operation must be run locally on the primary server laptop.\n")

    while True:
        username = input("Administrator username (min 3 characters): ").strip()
        if len(username) >= 3:
            break
        print("[ERROR] Username must be at least 3 characters.")

    full_name = input("Administrator full name (optional): ").strip() or None
    password = prompt_password("Administrator password (min 8 characters): ")

    try:
        user = svc.create_user(
            username=username,
            password=password,
            role="admin",
            full_name=full_name,
        )
        print("\n" + "=" * 70)
        print(f"✅ Administrator '{user.username}' created successfully!")
        print(f"Role:      ADMIN")
        print(f"User ID:   {user.user_id}")
        print("You can now log in at: http://127.0.0.1:8000/sales/login")
        print("=" * 70 + "\n")
        return 0
    except Exception as e:
        print(f"\n[ERROR] Failed to create administrator: {e}")
        return 1


def cmd_create_user(
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """Creates a new operator or admin user account."""
    svc = get_setup_auth_service(
        db_path=db_path,
        db_mode=db_mode,
        protected_roots=protected_roots,
        runtime_config=runtime_config,
    )
    print("=" * 70)
    print("Sales-AI User Account Creation")
    print("=" * 70)

    while True:
        username = input("Username: ").strip()
        if len(username) >= 3:
            if not svc.get_user_by_username(username):
                break
            print(f"[ERROR] User '{username}' already exists. Choose another.")
            continue
        print("[ERROR] Username must be at least 3 characters.")

    while True:
        role = input("Role (operator/admin) [operator]: ").strip().lower() or "operator"
        if role in ("operator", "admin"):
            break
        print("[ERROR] Role must be 'operator' or 'admin'.")

    full_name = input("Full Name (optional): ").strip() or None
    password = prompt_password(f"Password for '{username}': ")

    try:
        user = svc.create_user(
            username=username,
            password=password,
            role=role,
            full_name=full_name,
        )
        print("\n" + "=" * 70)
        print(f"✅ User '{user.username}' ({user.role.upper()}) created successfully!")
        print(f"User ID: {user.user_id}")
        print("=" * 70 + "\n")
        return 0
    except Exception as e:
        print(f"\n[ERROR] Failed to create user: {e}")
        return 1


def cmd_list_users(
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """Lists all registered operator and admin accounts."""
    svc = get_setup_auth_service(
        db_path=db_path,
        db_mode=db_mode,
        protected_roots=protected_roots,
        runtime_config=runtime_config,
    )
    users = svc.list_users()
    print("\n" + "=" * 70)
    print(f"Sales-AI Registered Accounts ({len(users)})")
    print("=" * 70)
    if not users:
        print("No user accounts found. Run: python scripts/setup_operators.py init-admin")
        print("=" * 70 + "\n")
        return 0

    print(f"{'Username':<15} {'Role':<10} {'Status':<10} {'Full Name':<20} {'Last Login':<22}")
    print("-" * 70)
    for u in users:
        status_str = "ACTIVE" if u.is_active else "DISABLED"
        last_login = u.last_login_at[:19] if u.last_login_at else "Never"
        fn = u.full_name or "-"
        print(f"{u.username:<15} {u.role.upper():<10} {status_str:<10} {fn:<20} {last_login:<22}")
    print("=" * 70 + "\n")
    return 0


def cmd_deactivate_user(
    username: Optional[str] = None,
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """Deactivates a user account and revokes all active sessions."""
    svc = None
    if runtime_config is not None or db_mode is not None or protected_roots is not None:
        svc = get_setup_auth_service(
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
            runtime_config=runtime_config,
        )
    if not username:
        username = input("Username to deactivate: ").strip()
    if not username:
        print("[ERROR] Username required.")
        return 1
    if svc is None:
        svc = get_setup_auth_service(
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
            runtime_config=runtime_config,
        )
    try:
        ok = svc.set_user_active(username, is_active=False)
        if ok:
            print(f"[SUCCESS] User '{username}' deactivated and all active sessions revoked.")
            return 0
        else:
            print(f"[ERROR] User '{username}' not found.")
            return 1
    except ValueError as e:
        print(f"[ERROR] {e}")
        return 1


def cmd_activate_user(
    username: Optional[str] = None,
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    """Activates a user account."""
    svc = None
    if runtime_config is not None or db_mode is not None or protected_roots is not None:
        svc = get_setup_auth_service(
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
            runtime_config=runtime_config,
        )
    if not username:
        username = input("Username to activate: ").strip()
    if not username:
        print("[ERROR] Username required.")
        return 1
    if svc is None:
        svc = get_setup_auth_service(
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
            runtime_config=runtime_config,
        )
    try:
        ok = svc.set_user_active(username, is_active=True)
        if ok:
            print(f"[SUCCESS] User '{username}' activated.")
            return 0
        else:
            print(f"[ERROR] User '{username}' not found.")
            return 1
    except ValueError as e:
        print(f"[ERROR] {e}")
        return 1


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[Union[ResolutionPolicy, BackendDbMode]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    args_list = list(sys.argv[1:]) if argv is None else list(argv)
    holder = DatabaseRuntimeConfigHolder()
    active_runtime: Optional[DatabaseRuntimeConfig] = None
    if runtime_config is not None:
        if not isinstance(runtime_config, DatabaseRuntimeConfig):
            raise TypeError(
                f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(runtime_config).__name__}"
            )
        active_runtime = holder.initialize(runtime_config)
        _validate_setup_runtime_config(
            active_runtime,
            db_path=db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
        )
    auth_kwargs = {
        "db_path": db_path,
        "db_mode": db_mode,
        "protected_roots": protected_roots,
        "runtime_config": active_runtime,
    }
    if not args_list:
        # Default interactive choice
        print("Sales-AI User Management CLI (SEC-01)")
        print("Commands:")
        print("  1. init-admin      - Create initial primary administrator account")
        print("  2. create-user     - Create second operator or administrator account")
        print("  3. list-users      - Display registered operator accounts")
        print("  4. deactivate-user - Deactivate an operator account and revoke sessions")
        print("  5. activate-user   - Activate an operator account")
        choice = input("\nEnter choice (1/2/3/4/5) or command: ").strip()
        if choice in ("1", "init-admin"):
            sys.exit(cmd_init_admin(**auth_kwargs))
        elif choice in ("2", "create-user"):
            sys.exit(cmd_create_user(**auth_kwargs))
        elif choice in ("3", "list-users"):
            sys.exit(cmd_list_users(**auth_kwargs))
        elif choice in ("4", "deactivate-user"):
            sys.exit(cmd_deactivate_user(**auth_kwargs))
        elif choice in ("5", "activate-user"):
            sys.exit(cmd_activate_user(**auth_kwargs))
        else:
            print("Invalid choice.")
            sys.exit(1)

    cmd = args_list[0].lower()
    arg_val = args_list[1] if len(args_list) > 1 else None
    if cmd in ("init-admin", "init"):
        sys.exit(cmd_init_admin(**auth_kwargs))
    elif cmd in ("create-user", "add-user"):
        sys.exit(cmd_create_user(**auth_kwargs))
    elif cmd in ("list-users", "list"):
        sys.exit(cmd_list_users(**auth_kwargs))
    elif cmd in ("deactivate-user", "deactivate"):
        sys.exit(cmd_deactivate_user(arg_val, **auth_kwargs))
    elif cmd in ("activate-user", "activate"):
        sys.exit(cmd_activate_user(arg_val, **auth_kwargs))
    else:
        print(f"Unknown command: {cmd}")
        print("Usage: python scripts/setup_operators.py [init-admin | create-user | list-users | deactivate-user | activate-user]")
        sys.exit(1)


if __name__ == "__main__":
    main()
