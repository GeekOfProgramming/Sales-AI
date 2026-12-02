"""Startup script for pyBIM-LLM Gateway Server & Multi-Laptop Access.
Binds to 0.0.0.0:8000 and optionally launches Cloudflare Tunnel for remote access.
"""

import sys
import io
import os

# Ensure UTF-8 stdout encoding with immediate line buffering for Windows
if hasattr(sys.stdout, "buffer") and getattr(sys.stdout, "encoding", "") != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)

import argparse
import subprocess
import socket
import threading
import time
from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any, Optional
import uvicorn

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.db_resolver import (
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ResolutionPolicy,
)
from sales_engine.db_runtime import (
    DatabaseRuntimeConfig,
    resolve_database_runtime_config,
)

LEGACY_APP_IMPORT_STRING = "backend.main:app"
CENTRALIZED_APP_IMPORT_STRING = "backend.main:create_centralized_operational_app"
OPERATIONAL_DB_PATH_ENV_VAR = "SALESAI_OPERATIONAL_DB_PATH"
EARLY_RELEASE_SEND_FLAG_ENV_VARS = (
    "OUTBOUND_SEND_ENABLED",
    "EMAIL_SEND_ENABLED",
    "PILOT_ALLOW_LIVE_SEND",
)
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off", "f"})


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sales-AI Uvicorn Gateway Server Launcher")
    parser.add_argument(
        "--centralized-operational",
        action="store_true",
        help=(
            "Activate explicit centralized operational DB runtime via "
            f"{CENTRALIZED_APP_IMPORT_STRING} (factory=True, reload=False)."
        ),
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional explicit primary SQLite database path (valid only with --centralized-operational).",
    )
    parser.add_argument(
        "--early-release-safe",
        action="store_true",
        help=(
            "Fail closed if any outbound email send flag is enabled and pin "
            "OUTBOUND_SEND_ENABLED, EMAIL_SEND_ENABLED, and PILOT_ALLOW_LIVE_SEND to 'false'."
        ),
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Override bind host (defaults to SALESAI_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override bind port (defaults to SALESAI_PORT or 8000).",
    )
    parser.add_argument(
        "--tunnel",
        action="store_true",
        help="Launch optional Cloudflare Quick Tunnel if cloudflared is present.",
    )
    return parser


def enforce_early_release_send_safety(
    env: Optional[MutableMapping[str, str]] = None,
) -> dict[str, str]:
    """
    Validate and enforce Early Release outbound send-off flags in ``env``.

    Fails closed (raises RuntimeError) if any send flag is explicitly configured
    to a non-falsy value. Pins unset/empty flags to ``"false"``.
    """
    target_env: MutableMapping[str, str] = os.environ if env is None else env
    effective: dict[str, str] = {}
    for var_name in EARLY_RELEASE_SEND_FLAG_ENV_VARS:
        raw_value = target_env.get(var_name)
        if raw_value is not None and raw_value.strip() != "":
            normalized = raw_value.strip().lower()
            if normalized not in _FALSY_ENV_VALUES:
                raise RuntimeError(
                    f"Early Release send safety violation: {var_name}={raw_value!r} "
                    "must be false/disabled when --early-release-safe is active."
                )
            effective[var_name] = raw_value.strip()
        else:
            target_env[var_name] = "false"
            effective[var_name] = "false"
    return effective


def preflight_centralized_operational_startup(
    *,
    db_path: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    repo_root: Optional[Path] = None,
) -> DatabaseRuntimeConfig:
    """
    Fail-closed preflight for centralized operational HTTP startup.

    Resolves the canonical DB path using ``ResolutionPolicy.CENTRALIZED_OPERATIONAL``
    (enforcing conflict detection across ``--db-path``, ``SALESAI_OPERATIONAL_DB_PATH``,
    ``SALES_OUTREACH_DB``, ``SALESAI_DB_PATH``, and ``SALESAI_CANDIDATES_DB``) and
    verifies that the target database file already exists on disk without creating
    files or opening SQLite.
    """
    env_map: Mapping[str, str] = os.environ if env is None else env
    effective_repo_root = REPO_ROOT if repo_root is None else repo_root

    ambient_operational_db = env_map.get(OPERATIONAL_DB_PATH_ENV_VAR)
    if ambient_operational_db is not None:
        ambient_cfg = resolve_database_runtime_config(
            db_path=ambient_operational_db,
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env=env_map,
            repo_root=effective_repo_root,
        )
        if db_path is not None:
            cli_cfg = resolve_database_runtime_config(
                db_path=db_path,
                policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                env=env_map,
                repo_root=effective_repo_root,
            )
            if not ambient_cfg.is_equivalent_to(cli_cfg):
                raise DatabaseConfigurationConflictError(
                    f"Conflicting database targets: --db-path resolves to "
                    f"'{cli_cfg.canonical_db_path}' while {OPERATIONAL_DB_PATH_ENV_VAR} "
                    f"resolves to '{ambient_cfg.canonical_db_path}'."
                )
            cfg = cli_cfg
        else:
            cfg = ambient_cfg
    else:
        cfg = resolve_database_runtime_config(
            db_path=db_path,
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env=env_map,
            repo_root=effective_repo_root,
        )

    if not cfg.canonical_db_path.is_file():
        raise DatabaseResolutionError(
            f"Centralized operational database file does not exist: {cfg.canonical_db_path}"
        )
    return cfg


def build_uvicorn_run_kwargs(
    args: argparse.Namespace,
    *,
    bind_host: str,
    bind_port: int,
) -> dict[str, Any]:
    """Build exact kwargs for ``uvicorn.run`` for centralized vs legacy startup."""
    if args.centralized_operational:
        return {
            "app": CENTRALIZED_APP_IMPORT_STRING,
            "host": bind_host,
            "port": bind_port,
            "factory": True,
            "reload": False,
            "log_level": "info",
        }
    return {
        "app": LEGACY_APP_IMPORT_STRING,
        "host": bind_host,
        "port": bind_port,
        "reload": True,
        "log_level": "info",
    }


def get_local_ips():
    """Retrieve local network RFC 1918 private IPv4 addresses."""
    import ipaddress
    ips = []
    try:
        hostname = socket.gethostname()
        for ip in socket.gethostbyname_ex(hostname)[2]:
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            try:
                addr = ipaddress.ip_address(ip)
                if addr.is_private and isinstance(addr, ipaddress.IPv4Address):
                    ips.append(ip)
            except ValueError:
                pass
    except Exception:
        pass
    return ips


def find_cloudflared():
    """Locate cloudflared.exe binary if present in workspace."""
    candidates = [
        Path(__file__).parent / "cloudflared.exe",
        Path(__file__).parent.parent / "local-ai-agent-starter" / "cloudflared.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.db_path is not None and not args.centralized_operational:
        print(
            "[ERROR] --db-path requires --centralized-operational.",
            file=sys.stderr,
            flush=True,
        )
        return 2

    effective_send_flags: Optional[dict[str, str]] = None
    if args.early_release_safe:
        try:
            effective_send_flags = enforce_early_release_send_safety(os.environ)
        except RuntimeError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
            return 2

    centralized_cfg: Optional[DatabaseRuntimeConfig] = None
    if args.centralized_operational:
        try:
            centralized_cfg = preflight_centralized_operational_startup(
                db_path=args.db_path,
                env=os.environ,
            )
        except (
            DatabaseConfigurationConflictError,
            DatabaseResolutionError,
            ValueError,
            TypeError,
        ) as exc:
            print(
                f"[ERROR] Centralized operational startup preflight failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return 2

        if args.db_path is not None:
            os.environ[OPERATIONAL_DB_PATH_ENV_VAR] = centralized_cfg.db_path_str

    bind_host = args.host or os.getenv("SALESAI_HOST", "127.0.0.1")
    bind_port = args.port if args.port is not None else int(os.getenv("SALESAI_PORT", "8000"))
    local_ips = get_local_ips()
    primary_lan_ip = os.getenv("SALESAI_LAN_IP") or (local_ips[0] if local_ips else None)

    print("=" * 70)
    print("Sales-AI Server")
    if centralized_cfg is not None:
        print("DB Runtime Mode: CENTRALIZED_OPERATIONAL (explicit factory, reload=False)")
        print(f"Canonical DB:    {centralized_cfg.db_path_str}")
    else:
        print("DB Runtime Mode: LEGACY (backend.main:app, reload=True)")
    if effective_send_flags is not None:
        flags_summary = ", ".join(f"{k}={v}" for k, v in effective_send_flags.items())
        print(f"Early Release:   SEND-OFF ENFORCED ({flags_summary})")
    print("Local (this laptop):")
    print(f"http://127.0.0.1:{bind_port}/sales")
    print("\nLAN (share with another laptop on the same Wi-Fi):")
    if primary_lan_ip:
        if bind_host == "0.0.0.0":
            print(f"http://{primary_lan_ip}:{bind_port}/sales")
        else:
            print(f"http://{primary_lan_ip}:{bind_port}/sales (Inactive - server bound to 127.0.0.1)")
    else:
        print("[No private LAN IPv4 detected]")
    print("\nAccess Scope: Private Local Network (No public internet exposure)")
    print("=" * 70)

    print("\n📍 Connectivity Details:")
    print(f"  • Sales Operator Console:      http://127.0.0.1:{bind_port}/sales")
    if primary_lan_ip and bind_host == "0.0.0.0":
        print(f"  • LAN Operator Console:        http://{primary_lan_ip}:{bind_port}/sales")
    print(f"  • Swagger API Documentation:   http://127.0.0.1:{bind_port}/docs")
    print(f"  • Health Check:                http://127.0.0.1:{bind_port}/health")

    enable_tunnel = os.environ.get("ENABLE_PUBLIC_TUNNEL", "").lower() in ("1", "true", "yes") or bool(args.tunnel)
    cloudflared_path = find_cloudflared()
    tunnel_proc = None
    if cloudflared_path and enable_tunnel:
        print(f"\n🌐 Starting Cloudflare Quick Tunnel using: {cloudflared_path}", flush=True)
        try:
            tunnel_proc = subprocess.Popen(
                [cloudflared_path, "tunnel", "--url", f"http://127.0.0.1:{bind_port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            def _watch_tunnel_output(proc):
                import re
                try:
                    for line in iter(proc.stdout.readline, ""):
                        if not line:
                            break
                        match = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                        if match:
                            base_url = match.group(0)
                            public_ui_url = f"{base_url}/ui"
                            print("\n" + "=" * 70, flush=True)
                            print("🎉 GLOBAL PUBLIC HTTPS TUNNEL READY FOR ANY CITY:", flush=True)
                            print(f"👉 LINK TO SHARE:  {public_ui_url}", flush=True)
                            print("=" * 70, flush=True)
                            print("  (Anyone anywhere in the world can open this link in their browser!)\n", flush=True)

                            # Save link to PUBLIC_URL.txt for easy copy-pasting
                            try:
                                url_file = Path(__file__).parent / "PUBLIC_URL.txt"
                                url_file.write_text(
                                    f"=== pyBIM-LLM Public Access Link ===\n\n"
                                    f"Web Studio UI (Share with anyone in any city):\n"
                                    f"{public_ui_url}\n\n"
                                    f"API Base URL:\n"
                                    f"{base_url}\n",
                                    encoding="utf-8",
                                )
                                print(f"💾 Link also saved to: {url_file.name}", flush=True)
                            except Exception:
                                pass

                            # Copy link to Windows clipboard automatically
                            try:
                                subprocess.run(
                                    ["clip.exe"],
                                    input=public_ui_url.encode("utf-8"),
                                    check=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                )
                                print("📋 Link automatically copied to your clipboard! Just press Ctrl+V to send.\n", flush=True)
                            except Exception:
                                pass
                            break
                except Exception:
                    pass

            tunnel_thread = threading.Thread(target=_watch_tunnel_output, args=(tunnel_proc,), daemon=True)
            tunnel_thread.start()
        except Exception as e:
            print(f"⚠️ Cloudflare tunnel notice: {e}", flush=True)

    uvicorn_kwargs = build_uvicorn_run_kwargs(
        args,
        bind_host=bind_host,
        bind_port=bind_port,
    )

    print("\n" + "-" * 70, flush=True)
    print(f"⚡ Starting Uvicorn Gateway on {bind_host}:{bind_port} ... (Press Ctrl+C to stop)", flush=True)
    print("-" * 70 + "\n", flush=True)

    try:
        # Enforce SO_EXCLUSIVEADDRUSE on Windows to prevent silent socket hijacking
        # and ensure conflicting processes fail immediately instead of running concurrently
        if sys.platform == "win32":
            orig_bind_socket = uvicorn.config.Config.bind_socket

            def safe_bind_socket(config_self):
                if config_self.uds is None and config_self.fd is None:
                    family = socket.AF_INET if ":" not in (config_self.host or "") else socket.AF_INET6
                    sock = socket.socket(family=family)
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    else:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        sock.bind((config_self.host, config_self.port))
                    except OSError as exc:
                        import logging
                        logger = logging.getLogger("uvicorn.error")
                        logger.error(f"[ERROR] Port {config_self.port} is already in use by another process. Startup aborted.")
                        sys.exit(1)
                    sock.set_inheritable(True)
                    return sock
                return orig_bind_socket(config_self)

            uvicorn.config.Config.bind_socket = safe_bind_socket

        uvicorn.run(**uvicorn_kwargs)
    finally:
        if tunnel_proc:
            tunnel_proc.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
