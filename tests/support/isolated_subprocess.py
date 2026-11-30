"""
tests/support/isolated_subprocess.py
Test-only fail-closed subprocess runner ensuring strictly isolated SQLite environments.
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
from typing import Any, Optional, Sequence, Union
from urllib.parse import unquote


# Resolve repository root dynamically relative to this helper file:
# tests/support/isolated_subprocess.py -> tests/support -> tests -> repo root
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

_CANONICAL_DB_KEYS = ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB")
_CANONICAL_DB_KEYS_UPPER = frozenset(k.upper() for k in _CANONICAL_DB_KEYS)

QA_ISOLATION_MARKER_ENV = "SALESAI_QA_ISOLATED_RUN"
QA_PROTECTED_ROOTS_ENV = "SALESAI_QA_PROTECTED_ROOTS"
QA_ALLOWED_ROOT_ENV = "SALESAI_QA_TEMP_ROOT"
QA_ALLOW_LIVE_ENV = "SALESAI_QA_ALLOW_LIVE"

# Protected operational checkout root (Windows default) — never opened or traversed by QA
DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT = Path("C:/Sales-AI/SalesAI/data")

# Explicit allowlist of OS/runtime environment variables safe to inherit into isolated QA runs.
# Explicitly excludes APPDATA, LOCALAPPDATA, USERPROFILE, PYTEST_ADDOPTS, PYTEST_PLUGINS,
# and all database, provider, SMTP, IMAP, JWT, and secret variables.
INHERITED_SYSTEM_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "COMSPEC",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "LANG",
        "LC_ALL",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TZ",
        "WINDIR",
    }
)

_OPERATIONAL_FILENAMES = (
    "sales_outreach.db",
    "sales_outreach.db.backup",
    "sales_outreach.db.bak",
    "sales_outreach.db-wal",
    "sales_outreach.db-shm",
    "sales_outreach.db-journal",
)

_WINDOWS_INVALID_PATH_CHARS = '<>|"*'

_ORIG_SQLITE_CONNECT = sqlite3.connect
_ORIG_DBAPI2_CONNECT = sqlite3.dbapi2.connect
_GUARD_ACTIVE_PROTECTED_ROOTS: tuple[Path, ...] = ()
_GUARD_INSTALLED: bool = False


def _to_normcase_path(resolved: Path) -> Path:
    """Return a normalized-case Path for case-insensitive containment comparisons."""
    return Path(os.path.normcase(str(resolved)))


def _is_same_or_within(candidate: Path, base_dir: Path) -> bool:
    """Return True if candidate equals base_dir or resides strictly beneath it."""
    return candidate == base_dir or candidate.is_relative_to(base_dir)


def _is_strictly_within(candidate: Path, base_dir: Path) -> bool:
    """Return True if candidate resides strictly beneath base_dir (and is not base_dir itself)."""
    return candidate != base_dir and candidate.is_relative_to(base_dir)


def _validate_and_normalize_fs_path(
    raw_path: Union[str, os.PathLike[str]],
    *,
    label: str,
) -> tuple[Path, Path]:
    """
    Validate a filesystem path without opening or creating any file, returning
    (resolved_path, normcase_resolved_path).
    """
    if isinstance(raw_path, (bytes, bytearray)):
        raise TypeError(f"{label} must be str or PathLike[str], not {type(raw_path).__name__}")

    try:
        raw_str = os.fspath(raw_path)
    except TypeError as exc:
        raise TypeError(f"{label} must be str or PathLike[str]") from exc

    if not isinstance(raw_str, str):
        raise TypeError(f"{label} os.fspath() must return str, not {type(raw_str).__name__}")

    if not raw_str or raw_str != raw_str.strip():
        raise ValueError(f"{label} must be non-empty without leading or trailing whitespace")

    if "\x00" in raw_str:
        raise ValueError(f"{label} contains NUL byte")

    lower_str = raw_str.lower()
    if lower_str == ":memory:" or lower_str.startswith("file:") or "?" in raw_str:
        raise ValueError(
            f"{label} must be an absolute filesystem path, not ':memory:' or SQLite URI: '{raw_str}'"
        )

    if raw_str.startswith(("\\\\", "//")):
        raise ValueError(f"{label} must not be a UNC or extended device path: '{raw_str}'")

    if os.name == "nt":
        colon_indices = [idx for idx, ch in enumerate(raw_str) if ch == ":"]
        if any(idx != 1 for idx in colon_indices) or (
            colon_indices == [1] and not raw_str[0].isalpha()
        ):
            raise ValueError(
                f"{label} contains invalid colon or alternate data stream syntax: '{raw_str}'"
            )
        if any(ch in raw_str for ch in _WINDOWS_INVALID_PATH_CHARS):
            raise ValueError(f"{label} contains invalid Windows path characters: '{raw_str}'")

    path_obj = Path(raw_str)
    if not path_obj.is_absolute():
        raise ValueError(f"{label} must be an absolute path; got relative path '{raw_str}'")

    try:
        resolved = path_obj.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} could not be resolved safely: '{raw_str}'") from exc

    if str(resolved).startswith(("\\\\", "//")):
        raise ValueError(f"{label} resolved to a UNC or extended device path: '{resolved}'")

    return resolved, _to_normcase_path(resolved)


def _get_repo_norm_paths() -> tuple[Path, Path]:
    """Return normcase Paths for repository root and repository data directory."""
    try:
        repo_root_resolved = _REPO_ROOT.resolve()
        repo_data_resolved = (_REPO_ROOT / "data").resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Unable to resolve repository operational boundaries safely") from exc
    return _to_normcase_path(repo_root_resolved), _to_normcase_path(repo_data_resolved)


def _get_default_protected_roots() -> tuple[Path, ...]:
    """
    Build normalized protected root paths without opening, reading, or traversing them.
    Includes the protected operational checkout data root, current repo data root,
    and any roots declared in SALESAI_QA_PROTECTED_ROOTS.
    """
    candidates: list[Path] = []
    if os.name == "nt":
        candidates.append(DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT)
    candidates.append(_REPO_ROOT / "data")

    env_roots = os.environ.get(QA_PROTECTED_ROOTS_ENV, "")
    if env_roots:
        for raw_entry in env_roots.split(os.pathsep):
            cleaned = raw_entry.strip()
            if cleaned:
                candidates.append(Path(cleaned))

    deduped: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            resolved = p.resolve()
        except (OSError, RuntimeError):
            resolved = Path(os.path.abspath(str(p)))
        norm = _to_normcase_path(resolved)
        key = str(norm)
        if key not in seen:
            seen.add(key)
            deduped.append(norm)
    return tuple(deduped)


def _check_not_operational(
    norm_target: Path,
    *,
    label: str,
    extra_protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> None:
    """Reject paths targeting protected operational roots, repo data/, or cwd operational files/backups."""
    protected_roots = list(_get_default_protected_roots())
    if extra_protected_roots:
        for entry in extra_protected_roots:
            _, norm_extra = _validate_and_normalize_fs_path(entry, label="protected_roots")
            protected_roots.append(norm_extra)

    for norm_root in protected_roots:
        if _is_same_or_within(norm_target, norm_root):
            raise PermissionError(
                f"CRITICAL TEST ISOLATION FAILURE: {label} resolves to protected operational "
                f"data directory '{norm_target}'"
            )

    try:
        cwd_resolved = Path.cwd().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Unable to resolve current working directory safely") from exc

    cwd_data = cwd_resolved / "data"
    try:
        cwd_backups_norm = _to_normcase_path((cwd_data / "backups").resolve())
        cwd_op_files = {
            _to_normcase_path((cwd_data / name).resolve()) for name in _OPERATIONAL_FILENAMES
        }
    except (OSError, RuntimeError) as exc:
        raise ValueError("Unable to resolve cwd-relative operational paths safely") from exc

    if _is_same_or_within(norm_target, cwd_backups_norm) or norm_target in cwd_op_files:
        raise PermissionError(
            f"CRITICAL TEST ISOLATION FAILURE: {label} resolves to protected operational "
            f"database or backup path '{norm_target}'"
        )


def _validate_trusted_dir(
    raw_dir: Union[str, os.PathLike[str]],
    *,
    label: str,
) -> tuple[Path, Path]:
    """Validate that a directory is a safe disposable root and cannot encompass repo/data."""
    resolved_dir, norm_dir = _validate_and_normalize_fs_path(raw_dir, label=label)

    if resolved_dir.exists() and not resolved_dir.is_dir():
        raise ValueError(f"{label} exists but is not a directory: '{resolved_dir}'")

    if resolved_dir.parent == resolved_dir:
        raise ValueError(f"{label} cannot be a filesystem root: '{resolved_dir}'")

    norm_repo_root, norm_repo_data = _get_repo_norm_paths()

    if (
        _is_same_or_within(norm_dir, norm_repo_data)
        or _is_strictly_within(norm_repo_data, norm_dir)
        or _is_same_or_within(norm_dir, norm_repo_root)
        or _is_strictly_within(norm_repo_root, norm_dir)
    ):
        raise PermissionError(
            f"CRITICAL TEST ISOLATION FAILURE: {label} '{resolved_dir}' overlaps or "
            f"encompasses the repository or operational data directory"
        )

    _check_not_operational(norm_dir, label=label)
    return resolved_dir, norm_dir


def _validate_command(cmd: Sequence[str]) -> None:
    """Ensure cmd is a non-empty list/tuple of NUL-free strings with non-empty executable."""
    if isinstance(cmd, (str, bytes, bytearray, memoryview)) or not isinstance(cmd, (list, tuple)):
        raise TypeError(
            f"cmd must be a list or tuple of strings, not {type(cmd).__name__}"
        )

    if len(cmd) == 0:
        raise ValueError("cmd must not be empty")

    for idx, arg in enumerate(cmd):
        if not isinstance(arg, str):
            raise TypeError(f"cmd[{idx}] must be str, not {type(arg).__name__}")
        if "\x00" in arg:
            raise ValueError(f"cmd[{idx}] contains NUL byte")

    if not cmd[0].strip():
        raise ValueError("cmd executable name (cmd[0]) must not be empty or whitespace-only")


def _parse_cli_db_paths(cmd: Sequence[str]) -> list[str]:
    """Extract all --db-path arguments from cmd sequence, failing closed on malformed flags."""
    extracted: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        arg = cmd[i]
        arg_lower = arg.lower()
        if arg_lower == "--db-path":
            if i + 1 >= n:
                raise ValueError(f"CLI argument '{arg}' is missing its path value")
            val = cmd[i + 1]
            if not val or not val.strip():
                raise ValueError(f"CLI argument '{arg}' has an empty or whitespace path value")
            if val != val.strip():
                raise ValueError(
                    f"CLI argument '{arg}' path value has leading or trailing whitespace: {val!r}"
                )
            if val.startswith("-"):
                raise ValueError(
                    f"CLI argument '{arg}' received option-like value '{val}' instead of a path"
                )
            extracted.append(val)
            i += 2
            continue
        if arg_lower.startswith("--db-path="):
            val = arg.split("=", 1)[1]
            if not val or not val.strip():
                raise ValueError(f"CLI argument '{arg}' has an empty or whitespace path value")
            if val != val.strip():
                raise ValueError(
                    f"CLI argument '{arg}' path value has leading or trailing whitespace: {val!r}"
                )
            if val.startswith("-"):
                raise ValueError(
                    f"CLI argument '{arg}' received option-like value '{val}' instead of a path"
                )
            extracted.append(val)
        i += 1
    return extracted


def _validate_extra_env(
    extra_env: Optional[Mapping[str, str]],
    *,
    norm_target: Path,
    isolated_db_path: Union[str, os.PathLike[str]],
) -> dict[str, str]:
    """Validate caller extra_env entries without mutating caller mappings or os.environ."""
    if extra_env is None:
        return {}

    if not isinstance(extra_env, Mapping):
        raise TypeError(f"extra_env must be a Mapping[str, str], not {type(extra_env).__name__}")

    clean_extra: dict[str, str] = {}
    seen_upper: dict[str, str] = {}

    for k, v in extra_env.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise TypeError("All keys and values in extra_env must be str")
        if not k or "\x00" in k or "\x00" in v:
            raise ValueError("extra_env contains empty key or NUL byte")

        k_upper = k.upper()
        if os.name == "nt":
            if k_upper in seen_upper:
                raise ValueError(
                    f"Duplicate case-insensitive key in extra_env: '{k}' conflicts with '{seen_upper[k_upper]}'"
                )
            seen_upper[k_upper] = k

        if k_upper in _CANONICAL_DB_KEYS_UPPER:
            _, norm_val = _validate_and_normalize_fs_path(v, label=f"extra_env['{k}']")
            _check_not_operational(norm_val, label=f"extra_env['{k}']")
            if norm_val != norm_target:
                raise ValueError(
                    f"Conflict in extra_env['{k}']: '{v}' does not match '{isolated_db_path}'"
                )
        else:
            clean_extra[k] = v

    return clean_extra


def parse_sqlite_target_path(
    database: Any,
    *,
    uri: bool = False,
) -> Optional[Path]:
    """
    Resolve a `sqlite3.connect` target into a canonical filesystem Path without opening it.

    Returns ``None`` for in-memory targets (``:memory:``, ``""``, ``file::memory:``,
    or ``mode=memory`` URIs). For filesystem paths and ``file:`` URIs, decodes percent
    encoding, strips query/fragment segments, resolves relative paths against CWD,
    and resolves symlinks/junctions via ``Path.resolve()``.
    """
    if not isinstance(database, (str, bytes, os.PathLike)):
        return None
    db_str = os.fsdecode(database)
    stripped = db_str.strip()
    if not stripped or stripped.lower() == ":memory:":
        return None

    is_uri = bool(uri) or stripped.lower().startswith("file:")
    if is_uri and stripped.lower().startswith("file:"):
        rest = stripped[5:]
        path_part, _, query_and_frag = rest.partition("?")
        path_part, _, _ = path_part.partition("#")
        query_only, _, _ = query_and_frag.partition("#")
        if path_part.strip().lower() == ":memory:":
            return None
        is_memory_mode = any(pair.strip().lower() == "mode=memory" for pair in query_only.split("&"))
        if is_memory_mode and not path_part.strip():
            return None

        decoded = unquote(path_part)
        if decoded.startswith("///"):
            # file:///C:/path on Windows -> C:/path ; file:///tmp/x on POSIX -> /tmp/x
            after = decoded[3:]
            if os.name == "nt" and len(after) >= 2 and after[0].isalpha() and after[1] == ":":
                decoded = after
            else:
                decoded = "/" + after
        elif decoded.startswith("//localhost/"):
            after = decoded[len("//localhost/"):]
            if os.name == "nt" and len(after) >= 2 and after[0].isalpha() and after[1] == ":":
                decoded = after
            else:
                decoded = "/" + after
        elif decoded.startswith("//"):
            # UNC host in file://server/share/path -> preserve UNC prefix so guards reject it
            pass
        elif os.name == "nt" and len(decoded) >= 3 and decoded[0] == "/" and decoded[1].isalpha() and decoded[2] == ":":
            decoded = decoded[1:]

        if not decoded or decoded.strip().lower() == ":memory:":
            return None
        raw_fs = decoded
    else:
        raw_fs = db_str

    p = Path(raw_fs)
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(raw_fs))


def is_path_prohibited_for_qa(
    target: Path,
    *,
    protected_roots: Sequence[Union[str, os.PathLike[str]]],
) -> Optional[str]:
    """
    Check whether ``target`` resolves inside any protected root or operational
    database/backup/sidecar location without touching the filesystem.
    Returns a human-readable violation reason or ``None`` when permitted.
    """
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(str(target)))

    if str(resolved).startswith(("\\\\", "//")):
        return f"UNC/device SQLite target is prohibited in offline QA: '{resolved}'"

    norm_target = _to_normcase_path(resolved)

    all_roots: list[Path] = []
    for root in protected_roots:
        try:
            r_res = Path(os.fspath(root)).resolve()
        except (OSError, RuntimeError):
            r_res = Path(os.path.abspath(os.fspath(root)))
        all_roots.append(_to_normcase_path(r_res))

    for norm_root in all_roots:
        if _is_same_or_within(norm_target, norm_root):
            return (
                f"Target '{resolved}' resolves inside protected QA boundary '{norm_root}'"
            )

    return None


def install_sqlite_connection_guard(
    *,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> tuple[Path, ...]:
    """
    Install a preventive in-process guard around ``sqlite3.connect`` that rejects
    ANY connection (including read-only ``?mode=ro`` URIs) resolving into protected
    roots or operational database/backup/sidecar locations BEFORE the original
    ``sqlite3.connect`` executes.

    Scope and honest limitations:
    - Guards ``sqlite3.connect`` and ``sqlite3.dbapi2.connect`` in the current Python process.
    - Child processes launched via ``run_isolated_subprocess`` or ``scripts/run_isolated_qa.py``
      inherit scrubbed environments and activate this guard pre-collection (via ``tests/conftest.py``
      or runner entrypoint wrapper under ``--noconftest``).
    - This is a preventive Python test-isolation control, NOT an operating-system kernel sandbox:
      it cannot intercept pre-bound ``from sqlite3 import connect`` aliases created before guard
      installation, direct ``sqlite3.Connection(...)`` calls if invoked outside ``connect()``,
      native C extensions bypassing ``sqlite3.connect``, or raw non-SQLite file I/O.
    """
    global _GUARD_ACTIVE_PROTECTED_ROOTS, _GUARD_INSTALLED

    roots_list: list[Path] = list(_get_default_protected_roots())
    if protected_roots:
        for r in protected_roots:
            try:
                res = Path(os.fspath(r)).resolve()
            except (OSError, RuntimeError):
                res = Path(os.path.abspath(os.fspath(r)))
            norm = _to_normcase_path(res)
            if norm not in roots_list:
                roots_list.append(norm)

    _GUARD_ACTIVE_PROTECTED_ROOTS = tuple(roots_list)

    def _guarded_sqlite_connect(database: Any, *args: Any, **kwargs: Any):
        uri_flag = bool(kwargs.get("uri", False))
        parsed = parse_sqlite_target_path(database, uri=uri_flag)
        if parsed is not None:
            reason = is_path_prohibited_for_qa(
                parsed,
                protected_roots=_GUARD_ACTIVE_PROTECTED_ROOTS,
            )
            if reason is not None:
                raise PermissionError(
                    f"CRITICAL QA ISOLATION GUARD: Blocked sqlite3.connect() before opening SQLite. {reason}"
                )
        return _ORIG_SQLITE_CONNECT(database, *args, **kwargs)

    sqlite3.connect = _guarded_sqlite_connect  # type: ignore[assignment]
    sqlite3.dbapi2.connect = _guarded_sqlite_connect  # type: ignore[assignment]
    _GUARD_INSTALLED = True
    return _GUARD_ACTIVE_PROTECTED_ROOTS


def uninstall_sqlite_connection_guard() -> None:
    """Restore original ``sqlite3.connect`` and ``sqlite3.dbapi2.connect`` cleanly."""
    global _GUARD_ACTIVE_PROTECTED_ROOTS, _GUARD_INSTALLED
    sqlite3.connect = _ORIG_SQLITE_CONNECT  # type: ignore[assignment]
    sqlite3.dbapi2.connect = _ORIG_DBAPI2_CONNECT  # type: ignore[assignment]
    _GUARD_ACTIVE_PROTECTED_ROOTS = ()
    _GUARD_INSTALLED = False


def build_scrubbed_qa_env(
    *,
    temp_root: Path,
    source_tree: Path,
    primary_db_path: Path,
    research_cache_db_path: Path,
    api_secrets_dir: Path,
    protected_roots: Sequence[Path],
    base_env: Optional[Mapping[str, str]] = None,
    extra_env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """
    Build a strictly allowlisted subprocess environment for isolated QA execution.
    Scrubs real credentials, real APPDATA/LOCALAPPDATA, PYTEST_ADDOPTS, PYTEST_PLUGINS,
    and ambient DB variables before Python imports any application or test code.
    """
    src_env = os.environ if base_env is None else base_env
    clean_env: dict[str, str] = {}

    for k, v in src_env.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if k.upper() in INHERITED_SYSTEM_ENV_ALLOWLIST:
            clean_env[k] = v

    appdata_dir = (temp_root / "appdata").resolve()
    local_appdata_dir = (temp_root / "localappdata").resolve()
    tmp_dir = (temp_root / "tmp").resolve()
    for d in (appdata_dir, local_appdata_dir, tmp_dir, api_secrets_dir.resolve()):
        d.mkdir(parents=True, exist_ok=True)

    primary_str = str(primary_db_path.resolve())
    research_str = str(research_cache_db_path.resolve())

    # Redirect Windows profile/temp directories away from real user profile
    clean_env["APPDATA"] = str(appdata_dir)
    clean_env["LOCALAPPDATA"] = str(local_appdata_dir)
    clean_env["TEMP"] = str(tmp_dir)
    clean_env["TMP"] = str(tmp_dir)

    # Canonical synthetic DB & cache overrides (set BEFORE importing application code)
    for key in _CANONICAL_DB_KEYS:
        clean_env[key] = primary_str
    clean_env["SALESAI_RESEARCH_CACHE_DB"] = research_str
    clean_env["SALESAI_API_SECRETS_DIR"] = str(api_secrets_dir.resolve())

    # Synthetic per-run signing/auth secrets prevent writes to data/.* secret files
    clean_env["SALESAI_ANALYSIS_AUTH_SECRET"] = secrets.token_hex(32)
    clean_env["PREVIEW_SIGNING_SECRET"] = secrets.token_hex(32)

    # Hard offline safety killswitches
    clean_env["EMAIL_SEND_ENABLED"] = "false"
    clean_env["OUTBOUND_SEND_ENABLED"] = "false"
    clean_env["PILOT_ALLOW_LIVE_SEND"] = "false"
    clean_env["OUTBOUND_AUTO_SENT_RECONCILE"] = "false"
    clean_env["SALESAI_BUDGET_ENABLED"] = "false"
    clean_env["SALESAI_LLM_GATEWAY_ENABLED"] = "false"

    # Controlled pytest plugin loading, no user-site packages, and zero bytecode pollution
    clean_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONPATH"] = str(source_tree.resolve())

    # Explicit QA isolation contract markers consumed by tests/conftest.py pre-collection
    clean_env[QA_ISOLATION_MARKER_ENV] = "1"
    clean_env[QA_ALLOWED_ROOT_ENV] = str(temp_root.resolve())
    clean_env[QA_PROTECTED_ROOTS_ENV] = os.pathsep.join(
        str(Path(r).resolve()) for r in protected_roots
    )

    if extra_env:
        for k, v in extra_env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise TypeError("extra_env keys and values must be str")
            if not k or "\x00" in k or "\x00" in v:
                raise ValueError("extra_env contains empty key or NUL byte")
            clean_env[k] = v

    return clean_env


def run_isolated_subprocess(
    cmd: Sequence[str],
    *,
    isolated_db_path: Union[str, os.PathLike[str]],
    trusted_dir: Optional[Union[str, os.PathLike[str]]] = None,
    extra_env: Optional[Mapping[str, str]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """
    Execute a subprocess with strictly enforced, fail-closed database isolation.

    Guarantees:
    1. Rejects non-False 'shell' and direct 'env' kwargs unconditionally.
    2. Requires cmd to be a non-empty list/tuple of strings (rejects str/bytes commands).
    3. Validates isolated_db_path as a clean, absolute filesystem path outside operational paths
       and strictly contained within trusted_dir (defaulting to tempfile.gettempdir()).
    4. Validates all CLI --db-path arguments against isolated_db_path and trusted_dir.
    5. Validates extra_env conflicts case-insensitively on Windows and populates identical
       SALES_OUTREACH_DB, SALESAI_DB_PATH, and SALESAI_CANDIDATES_DB values.
    6. Does not mutate parent os.environ and never creates or opens any SQLite file.
    """
    if "shell" in kwargs and kwargs["shell"] is not False:
        raise ValueError(
            "run_isolated_subprocess unconditionally rejects non-False 'shell' to prevent shell-parsing bypass."
        )

    if "env" in kwargs:
        raise ValueError(
            "Passing 'env' directly to run_isolated_subprocess is forbidden to prevent isolation bypass. "
            "Use 'extra_env' instead."
        )

    _validate_command(cmd)

    resolved_target, norm_target = _validate_and_normalize_fs_path(
        isolated_db_path, label="isolated_db_path"
    )
    if resolved_target.exists() and resolved_target.is_dir():
        raise ValueError(
            f"isolated_db_path must point to a file path, not an existing directory: '{resolved_target}'"
        )

    _check_not_operational(
        norm_target,
        label="isolated_db_path",
        extra_protected_roots=protected_roots,
    )

    boundary_dir = trusted_dir if trusted_dir is not None else tempfile.gettempdir()
    boundary_label = "trusted_dir" if trusted_dir is not None else "default temp directory"
    _, norm_trusted_dir = _validate_trusted_dir(boundary_dir, label=boundary_label)

    if not _is_strictly_within(norm_target, norm_trusted_dir):
        raise PermissionError(
            f"CRITICAL TEST ISOLATION FAILURE: isolated_db_path '{resolved_target}' escapes "
            f"trusted disposable directory '{norm_trusted_dir}'"
        )

    # Validate all CLI --db-path arguments in cmd
    for cp in _parse_cli_db_paths(cmd):
        resolved_cli, norm_cli = _validate_and_normalize_fs_path(cp, label="CLI --db-path")
        _check_not_operational(
            norm_cli,
            label="CLI --db-path",
            extra_protected_roots=protected_roots,
        )
        if not _is_strictly_within(norm_cli, norm_trusted_dir):
            raise PermissionError(
                f"CRITICAL TEST ISOLATION FAILURE: CLI --db-path '{resolved_cli}' escapes "
                f"trusted disposable directory '{norm_trusted_dir}'"
            )
        if norm_cli != norm_target:
            raise ValueError(
                f"CLI --db-path mismatch: command specifies '{cp}' but runner requires '{isolated_db_path}'"
            )

    clean_extra_env = _validate_extra_env(
        extra_env,
        norm_target=norm_target,
        isolated_db_path=isolated_db_path,
    )

    # Construct child environment without mutating parent os.environ
    child_env = os.environ.copy()

    # Strip existing DB keys case-insensitively from child_env
    for existing_key in [k for k in child_env if k.upper() in _CANONICAL_DB_KEYS_UPPER]:
        child_env.pop(existing_key, None)

    if os.name == "nt" and clean_extra_env:
        extra_upper = {k.upper() for k in clean_extra_env}
        for existing_key in [k for k in child_env if k.upper() in extra_upper]:
            child_env.pop(existing_key, None)

    child_env.update(clean_extra_env)

    target_str = str(resolved_target)
    for k in _CANONICAL_DB_KEYS:
        child_env[k] = target_str

    return subprocess.run(cmd, env=child_env, **kwargs)
