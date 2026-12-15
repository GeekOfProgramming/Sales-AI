#!/usr/bin/env python3
"""
scripts/run_isolated_qa.py
Controlled, disposable-tree QA runner for Sales-AI (QA-01A).

Guarantees:
1. Requires explicit reviewed test module/node selection (no unrestricted discovery).
2. Uses only the verified development repository Python interpreter (.venv).
3. Creates a unique runner-owned disposable source-only tree copying ONLY an
   allowlist of source, test, template, static, and config files — strictly
   excluding .git, .venv, .env*, data/, *.db*, backups, credentials, and caches.
4. Rejects symlinks and Windows NTFS junctions encountered in copied trees so
   source copying cannot reach protected operational resources.
5. Executes pytest inside a scrubbed allowlisted subprocess environment with:
   - PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
   - PYTHONDONTWRITEBYTECODE=1
   - Scrubbed PYTEST_ADDOPTS / PYTEST_PLUGINS / real credentials / real APPDATA
   - Redirected APPDATA, LOCALAPPDATA, SALESAI_API_SECRETS_DIR, and synthetic temp DBs
6. Preserves stdout, stderr, warnings, and exact exit status.
7. Cleans up ONLY its own unique temporary directory on exit.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Optional, Sequence
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.support.isolated_subprocess import (
    DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT,
    _validate_trusted_dir,
    build_scrubbed_qa_env,
)

# Explicit source-only copy allowlist
ALLOWED_COPY_DIRS: tuple[str, ...] = (
    "backend",
    "sales_engine",
    "scripts",
    "tests",
    "config",
)
ALLOWED_COPY_ROOT_FILES: tuple[str, ...] = (
    "pytest.ini",
    "backup_sales_ai.ps1",
    "start_sales_ai.ps1",
)

# Strict exclusion rules (checked at every copied directory level)
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "data",
        "backups",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "reports",
        "logs",
        "tmp",
        "api-secrets",
        "node_modules",
    }
)
EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".db.backup",
    ".db.bak",
    ".sqlite",
    ".sqlite3",
    ".enc",
    ".pyc",
    ".pyo",
    ".key",
    ".pem",
)
EXCLUDED_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".analysis_auth_secret",
        ".preview_signing_secret",
        ".mailbox_credentials.enc",
        ".mailbox_sync.lock",
    }
)

# Explicit allowlist mapping logical CLI plugin names to verified pytest11 entry-point targets.
# Keeps PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 active while ensuring real pytest hook registration.
REVIEWED_OPTIONAL_PLUGINS: dict[str, str] = {
    "pytest_asyncio": "pytest_asyncio.plugin",
}

# Explicitly approved uncommitted relative prefixes/files for QA-in-progress execution
APPROVED_UNTRACKED_QA_PATHS: tuple[str, ...] = (
    "scripts/run_isolated_qa.py",
    "tests/support/authenticated_client.py",
    "tests/support/browser_isolation.py",
    "tests/support/isolated_subprocess.py",
    "tests/conftest.py",
)

# Dedicated QA Playwright browser cache outside Git, outside operational checkout, and outside user profile
APPROVED_PLAYWRIGHT_BROWSER_CACHE: Path = (REPO_ROOT.parent / "pw-browsers").resolve()

# Flags that callers must not override through raw pytest_args
FORBIDDEN_EXTRA_PYTEST_PREFIXES: tuple[str, ...] = (
    "-p",
    "--override-ini",
    "-o",
    "-c",
    "--noconftest",
    "--rootdir",
    "--confcutdir",
    "--basetemp",
)


def _remove_tree_force(root: Path) -> None:
    """Remove runner-owned temp directory reliably on Windows even when read-only files exist (e.g. .git objects)."""
    def _onexc(func, path, exc_info):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            pass

    if root.exists():
        shutil.rmtree(root, onexc=_onexc)


def _is_reparse_point_or_symlink(path: Path) -> bool:
    """Detect POSIX/Windows symlinks AND Windows NTFS directory junctions without following them."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def _is_excluded_file(filename: str) -> bool:
    lower = filename.lower()
    if lower in EXCLUDED_FILE_NAMES:
        return True
    if lower == ".env" or lower.startswith(".env.") or lower.endswith(".env"):
        return True
    return any(lower.endswith(sfx) for sfx in EXCLUDED_FILE_SUFFIXES)


def resolve_dev_python_interpreter(
    repo_root: Path = REPO_ROOT,
    override: Optional[Path] = None,
) -> Path:
    """
    Return the verified development repository Python interpreter.
    Rejects interpreters pointing outside the development checkout (or operational paths).
    """
    resolved_repo = repo_root.resolve()
    if override is not None:
        candidate = Path(override)
        if not candidate.is_absolute():
            raise ValueError(f"python_exe override must be an absolute path: '{override}'")
        if _is_reparse_point_or_symlink(candidate):
            raise PermissionError(f"Refusing symlink/reparse Python interpreter: '{candidate}'")
        resolved = candidate.resolve()
        if os.name == "nt":
            op_root = DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT.parent.resolve()
            if resolved == op_root or resolved.is_relative_to(op_root):
                raise PermissionError(
                    f"Refusing Python interpreter inside protected operational checkout: '{resolved}'"
                )
        if not resolved.is_file():
            raise FileNotFoundError(f"Configured Python interpreter does not exist: '{resolved}'")
        return resolved

    venv_py = (
        resolved_repo / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else resolved_repo / ".venv" / "bin" / "python"
    )
    if not venv_py.is_file():
        raise FileNotFoundError(
            f"Development virtual environment Python not found at expected path: '{venv_py}'"
        )
    return venv_py


def validate_selected_test_targets(
    targets: Sequence[str],
    *,
    source_root: Path = REPO_ROOT,
) -> list[str]:
    """
    Validate explicit test module/node selections:
    - Non-empty (no unrestricted discovery).
    - Every file target resides strictly inside `<source_root>/tests/` without `..`, NUL,
      or symlink/junction escapes.
    """
    if not targets:
        raise ValueError(
            "At least one explicit reviewed test module must be specified. "
            "Unrestricted pytest discovery is disabled by design."
        )

    resolved_root = source_root.resolve()
    tests_dir = (resolved_root / "tests").resolve()
    normalized_targets: list[str] = []

    for raw in targets:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"Invalid empty test target: {raw!r}")
        if "\x00" in raw:
            raise ValueError(f"Test target contains NUL byte: {raw!r}")
        if raw.startswith("-"):
            raise ValueError(f"Option-like string is not a valid test target: {raw!r}")

        file_part, sep, node_part = raw.partition("::")
        if Path(file_part).is_absolute():
            raise ValueError(f"Test target must be relative to repository root (tests/...): {raw!r}")

        rel_path = Path(file_part)
        if ".." in rel_path.parts:
            raise ValueError(f"Path traversal '..' is forbidden in test target: {raw!r}")

        full_path = resolved_root / rel_path
        # Check every component for symlinks/junctions before resolving
        cur = resolved_root
        for part in rel_path.parts:
            cur = cur / part
            if _is_reparse_point_or_symlink(cur):
                raise PermissionError(f"Symlink/junction forbidden in test target path: '{cur}'")

        resolved_target = full_path.resolve()
        if not (resolved_target == tests_dir or resolved_target.is_relative_to(tests_dir)):
            raise ValueError(f"Test target must reside under 'tests/': {raw!r}")
        if not resolved_target.exists():
            raise FileNotFoundError(f"Selected test target does not exist: '{rel_path}'")

        clean_rel = resolved_target.relative_to(resolved_root).as_posix()
        normalized_targets.append(f"{clean_rel}{sep}{node_part}" if sep else clean_rel)

    return normalized_targets


def _copy_directory_safe(src_dir: Path, dst_dir: Path) -> None:
    """Recursively copy a source directory while rejecting symlinks/junctions and excluding non-source files."""
    if _is_reparse_point_or_symlink(src_dir):
        raise PermissionError(
            f"CRITICAL QA ISOLATION FAILURE: Refusing to copy symlink or junction directory '{src_dir}'"
        )

    dst_dir.mkdir(parents=True, exist_ok=True)
    with os.scandir(src_dir) as entries:
        for entry in entries:
            entry_path = Path(entry.path)
            name = entry.name
            if _is_reparse_point_or_symlink(entry_path):
                raise PermissionError(
                    f"CRITICAL QA ISOLATION FAILURE: Refusing to copy symlink or junction '{entry_path}'"
                )
            if entry.is_dir(follow_symlinks=False):
                if name.lower() in EXCLUDED_DIR_NAMES:
                    continue
                _copy_directory_safe(entry_path, dst_dir / name)
            elif entry.is_file(follow_symlinks=False):
                if _is_excluded_file(name):
                    continue
                shutil.copy2(entry_path, dst_dir / name)


def _is_in_allowed_copy_scope(rel_posix: str) -> bool:
    if rel_posix in ALLOWED_COPY_ROOT_FILES:
        return True
    parts = rel_posix.split("/")
    if not parts or parts[0] not in ALLOWED_COPY_DIRS:
        return False
    if any(part.lower() in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return False
    return not _is_excluded_file(parts[-1])


def _is_approved_untracked_file(
    rel_posix: str,
    *,
    validated_targets: Sequence[str],
    approved_untracked: Sequence[str],
) -> bool:
    target_files = {t.partition("::")[0] for t in validated_targets}
    if rel_posix in target_files or rel_posix in APPROVED_UNTRACKED_QA_PATHS or rel_posix in approved_untracked:
        return _is_in_allowed_copy_scope(rel_posix)
    return False


def _enumerate_git_files(source_root: Path) -> Optional[tuple[list[str], list[str]]]:
    """
    When ``source_root`` is a genuine Git worktree, return (tracked_paths, untracked_paths)
    via ``git ls-files``. Returns ``None`` if ``source_root`` is not a Git repository.
    """
    if not (source_root / ".git").exists():
        return None
    chk = subprocess.run(
        ["git", "-C", str(source_root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
        return None

    tracked_res = subprocess.run(
        [
            "git",
            "-C",
            str(source_root),
            "ls-files",
            "-z",
            "--",
            *ALLOWED_COPY_DIRS,
            *ALLOWED_COPY_ROOT_FILES,
        ],
        capture_output=True,
    )
    if tracked_res.returncode != 0:
        return None

    untracked_res = subprocess.run(
        [
            "git",
            "-C",
            str(source_root),
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *ALLOWED_COPY_DIRS,
            *ALLOWED_COPY_ROOT_FILES,
        ],
        capture_output=True,
    )
    if untracked_res.returncode != 0:
        return None

    tracked = [
        p.decode("utf-8", errors="surrogateescape")
        for p in tracked_res.stdout.split(b"\x00")
        if p
    ]
    untracked = [
        p.decode("utf-8", errors="surrogateescape")
        for p in untracked_res.stdout.split(b"\x00")
        if p
    ]
    return tracked, untracked


def _copy_listed_relative_files(
    source_root: Path,
    dest_tree: Path,
    rel_paths: Sequence[str],
) -> None:
    resolved_root = source_root.resolve()
    for rel_posix in rel_paths:
        if not _is_in_allowed_copy_scope(rel_posix):
            continue
        rel_path = Path(rel_posix)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            continue
        cur = resolved_root
        for part in rel_path.parts:
            cur = cur / part
            if _is_reparse_point_or_symlink(cur):
                raise PermissionError(
                    f"CRITICAL QA ISOLATION FAILURE: Refusing to copy symlink or junction '{cur}'"
                )
        src_file = resolved_root / rel_path
        if not src_file.is_file():
            continue
        dst_file = dest_tree / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)


def build_disposable_source_tree(
    source_root: Path,
    dest_tree: Path,
    *,
    include_conftest: bool = True,
    validated_targets: Sequence[str] = (),
    approved_untracked: Sequence[str] = (),
) -> Path:
    """
    Populate ``dest_tree`` with ONLY the reviewed source/test/config allowlist from
    ``source_root``.

    When ``source_root`` is a Git worktree, copies ONLY reviewed Git-tracked files plus
    explicitly approved uncommitted/target files (preventing arbitrary untracked private
    files inside allowed directories from entering the disposable tree). For non-Git
    synthetic test repositories, falls back to the strict safe directory copy filter.
    Rejects symlinks and Windows NTFS junctions in all modes.
    """
    resolved_src = source_root.resolve()
    dest_tree.mkdir(parents=True, exist_ok=True)

    git_lists = _enumerate_git_files(resolved_src)
    if git_lists is not None:
        tracked_files, untracked_files = git_lists
        approved_extra = [
            rel
            for rel in untracked_files
            if _is_approved_untracked_file(
                rel,
                validated_targets=validated_targets,
                approved_untracked=approved_untracked,
            )
        ]
        # Verify directory trees don't harbor sneaky symlinks even before individual copies
        _copy_listed_relative_files(resolved_src, dest_tree, [*tracked_files, *approved_extra])
    else:
        for rel_dir in ALLOWED_COPY_DIRS:
            src_dir = resolved_src / rel_dir
            if src_dir.exists():
                _copy_directory_safe(src_dir, dest_tree / rel_dir)

        for root_file in ALLOWED_COPY_ROOT_FILES:
            src_file = resolved_src / root_file
            if src_file.exists():
                if _is_reparse_point_or_symlink(src_file):
                    raise PermissionError(
                        f"CRITICAL QA ISOLATION FAILURE: Refusing to copy symlink/junction '{src_file}'"
                    )
                if src_file.is_file() and not _is_excluded_file(src_file.name):
                    shutil.copy2(src_file, dest_tree / root_file)

    if not include_conftest:
        conftest_copy = dest_tree / "tests" / "conftest.py"
        if conftest_copy.exists():
            conftest_copy.unlink()

    return dest_tree


def _has_chromium_binary(cache_root: Path) -> bool:
    """Return True if cache_root contains an installed non-symlink Chromium or headless-shell binary."""
    candidate_patterns = (
        ("chromium-*", "chrome-win64", "chrome.exe"),
        ("chromium-*", "chrome-win", "chrome.exe"),
        ("chromium_headless_shell-*", "chrome-headless-shell-win64", "chrome-headless-shell.exe"),
        ("chromium_headless_shell-*", "chrome-win", "headless_shell.exe"),
        ("chromium-*", "chrome-linux", "chrome"),
        ("chromium_headless_shell-*", "chrome-linux", "headless_shell"),
    )
    for top_glob, subdir, exe_name in candidate_patterns:
        for top_dir in cache_root.glob(top_glob):
            if _is_reparse_point_or_symlink(top_dir):
                raise PermissionError(
                    f"CRITICAL QA ISOLATION FAILURE: Refusing symlink/junction in browser cache: '{top_dir}'"
                )
            exe_path = top_dir / subdir / exe_name
            if exe_path.exists():
                if _is_reparse_point_or_symlink(top_dir / subdir) or _is_reparse_point_or_symlink(exe_path):
                    raise PermissionError(
                        f"CRITICAL QA ISOLATION FAILURE: Refusing symlink/junction browser binary: '{exe_path}'"
                    )
                if exe_path.is_file():
                    return True
    return False


def validate_playwright_browser_cache(
    cache_dir: Optional[Path] = None,
    *,
    approved_cache: Path = APPROVED_PLAYWRIGHT_BROWSER_CACHE,
    protected_roots: Sequence[Path] = (),
    repo_root: Path = REPO_ROOT,
) -> Path:
    """
    Fail-closed validator for the explicitly authorized dedicated QA Playwright browser cache.
    Rejects relative/UNC paths, symlinks/junctions, non-approved external paths, protected roots,
    and missing Chromium binaries without triggering any automatic download.
    """
    raw_target = approved_cache if cache_dir is None else Path(cache_dir)
    raw_str = str(raw_target)
    if "\x00" in raw_str or raw_str.startswith(("\\\\", "//")):
        raise ValueError(f"Invalid browser cache path: '{raw_str}'")
    if not raw_target.is_absolute():
        raise ValueError(f"Browser cache path must be absolute: '{raw_str}'")

    # Reject symlinks/NTFS junctions along every component before resolving
    cur = Path(raw_target.anchor)
    for part in raw_target.parts[1:]:
        cur = cur / part
        if _is_reparse_point_or_symlink(cur):
            raise PermissionError(
                f"CRITICAL QA ISOLATION FAILURE: Refusing symlink/junction in browser cache path: '{cur}'"
            )

    resolved = raw_target.resolve()
    resolved_approved = approved_cache.resolve()
    norm_resolved = Path(os.path.normcase(str(resolved)))
    norm_approved = Path(os.path.normcase(str(resolved_approved)))

    # Reject protected roots (operational checkout, repo checkout, and caller protected roots)
    forbidden_roots: list[Path] = [repo_root.resolve(), *(Path(p).resolve() for p in protected_roots)]
    if os.name == "nt":
        forbidden_roots.append(DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT.parent.resolve())
    for root in forbidden_roots:
        norm_root = Path(os.path.normcase(str(root)))
        if norm_resolved == norm_root or norm_resolved.is_relative_to(norm_root):
            raise PermissionError(
                f"CRITICAL QA ISOLATION FAILURE: Browser cache path resides inside protected root '{root}': '{resolved}'"
            )

    if norm_resolved != norm_approved:
        raise PermissionError(
            f"CRITICAL QA ISOLATION FAILURE: Unapproved browser cache path '{resolved}'. "
            f"Only the dedicated QA browser cache '{resolved_approved}' is authorized."
        )

    if not resolved.is_dir():
        raise FileNotFoundError(
            f"Approved Playwright browser cache directory does not exist: '{resolved}'. "
            "Automatic browser downloads are disabled during QA execution."
        )

    if not _has_chromium_binary(resolved):
        raise FileNotFoundError(
            f"Approved Playwright browser cache '{resolved}' does not contain required Chromium binaries. "
            "Automatic browser downloads are disabled during QA execution."
        )

    return resolved


def run_isolated_qa(
    targets: Sequence[str],
    *,
    source_root: Path = REPO_ROOT,
    python_exe: Optional[Path] = None,
    temp_base: Optional[Path] = None,
    plugins: Sequence[str] = (),
    noconftest: bool = False,
    trace_plugins: bool = False,
    pytest_args: Sequence[str] = (),
    extra_protected_roots: Sequence[Path] = (),
    extra_env: Optional[dict[str, str]] = None,
    allow_browser_cache: bool = False,
    browser_cache_dir: Optional[Path] = None,
    approved_browser_cache: Path = APPROVED_PLAYWRIGHT_BROWSER_CACHE,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """
    Execute explicitly selected pytest modules inside a unique disposable source-only tree
    with scrubbed allowlisted environment, controlled plugin loading, and guaranteed
    runner-owned temporary cleanup.
    """
    resolved_src = source_root.resolve()
    validated_targets = validate_selected_test_targets(targets, source_root=resolved_src)
    interpreter = resolve_dev_python_interpreter(repo_root=resolved_src, override=python_exe)

    resolved_plugins: list[str] = []
    seen_plugins: set[str] = set()
    for plugin in plugins:
        if plugin not in REVIEWED_OPTIONAL_PLUGINS:
            raise ValueError(
                f"Unreviewed pytest plugin '{plugin}' is not in REVIEWED_OPTIONAL_PLUGINS "
                f"({sorted(REVIEWED_OPTIONAL_PLUGINS)})."
            )
        target_module = REVIEWED_OPTIONAL_PLUGINS[plugin]
        if target_module not in seen_plugins:
            seen_plugins.add(target_module)
            resolved_plugins.append(target_module)

    for arg in pytest_args:
        if not isinstance(arg, str):
            raise TypeError(f"pytest_args entries must be str, not {type(arg).__name__}")
        for forbidden in FORBIDDEN_EXTRA_PYTEST_PREFIXES:
            if arg == forbidden or arg.startswith(forbidden + "="):
                raise ValueError(
                    f"Pytest isolation/plugin override argument '{arg}' is forbidden in pytest_args."
                )
        if arg.startswith("-p") and len(arg) > 2:
            raise ValueError(
                f"Pytest plugin override '{arg}' is forbidden; use explicit reviewed 'plugins='."
            )

    if temp_base is not None:
        resolved_base, _ = _validate_trusted_dir(temp_base, label="temp_base")
    else:
        resolved_base, _ = _validate_trusted_dir(tempfile.gettempdir(), label="default temp_base")

    run_dir = (resolved_base / f"sqa_{uuid.uuid4().hex[:10]}").resolve()
    tree_dir = run_dir / "src"
    db_dir = run_dir / "db"
    secrets_dir = run_dir / "sec"
    pytest_basetemp = run_dir / "tmp" / "p"

    protected_roots: list[Path] = [resolved_src / "data"]
    if os.name == "nt":
        protected_roots.append(DEFAULT_PROTECTED_OPERATIONAL_DATA_ROOT)
    protected_roots.extend(Path(p).resolve() for p in extra_protected_roots)

    if browser_cache_dir is not None and not allow_browser_cache:
        raise ValueError("browser_cache_dir requires allow_browser_cache=True")

    effective_extra_env: dict[str, str] = dict(extra_env) if extra_env else {}
    for k in list(effective_extra_env.keys()):
        if k.upper() == "PLAYWRIGHT_BROWSERS_PATH":
            raise ValueError(
                "PLAYWRIGHT_BROWSERS_PATH cannot be passed via extra_env; use allow_browser_cache=True."
            )

    if allow_browser_cache:
        validated_browser_cache = validate_playwright_browser_cache(
            browser_cache_dir,
            approved_cache=approved_browser_cache,
            protected_roots=protected_roots,
            repo_root=resolved_src,
        )
        effective_extra_env["PLAYWRIGHT_BROWSERS_PATH"] = str(validated_browser_cache)
        effective_extra_env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"

    try:
        run_dir.mkdir(parents=True, exist_ok=False)
        db_dir.mkdir(parents=True, exist_ok=True)
        secrets_dir.mkdir(parents=True, exist_ok=True)

        build_disposable_source_tree(
            source_root=resolved_src,
            dest_tree=tree_dir,
            include_conftest=not noconftest,
            validated_targets=validated_targets,
        )

        child_env = build_scrubbed_qa_env(
            temp_root=run_dir,
            source_tree=tree_dir,
            primary_db_path=db_dir / "sales_outreach_qa.db",
            research_cache_db_path=db_dir / "research_cache_qa.db",
            api_secrets_dir=secrets_dir,
            protected_roots=protected_roots,
            extra_env=effective_extra_env or None,
        )

        pytest_cli_args: list[str] = [
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            f"--basetemp={pytest_basetemp}",
        ]
        if noconftest:
            pytest_cli_args.append("--noconftest")
        if trace_plugins:
            pytest_cli_args.append("--trace-config")
        for plugin_module in resolved_plugins:
            pytest_cli_args.extend(["-p", plugin_module])
        pytest_cli_args.extend(pytest_args)
        pytest_cli_args.extend(validated_targets)

        if noconftest:
            # Install pre-collection SQLite connection guard even when tests/conftest.py is excluded
            bootstrap_code = (
                "import sys; "
                "from tests.support.isolated_subprocess import install_sqlite_connection_guard; "
                "install_sqlite_connection_guard(); "
                "import pytest; "
                "sys.exit(pytest.main(sys.argv[1:]))"
            )
            cmd = [str(interpreter), "-c", bootstrap_code, *pytest_cli_args]
        else:
            cmd = [str(interpreter), "-m", "pytest", *pytest_cli_args]

        return subprocess.run(
            cmd,
            cwd=str(tree_dir),
            env=child_env,
            text=True,
            capture_output=capture_output,
        )
    finally:
        # Clean up ONLY this invocation's uniquely created directory
        if run_dir.exists() and run_dir.name.startswith("sqa_"):
            _remove_tree_force(run_dir)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sales-AI Isolated Disposable-Tree QA Runner (QA-01A)"
    )
    parser.add_argument(
        "targets",
        nargs="+",
        help="Explicit test module paths under tests/ (e.g. tests/test_qa_safety_contract.py)",
    )
    parser.add_argument(
        "--noconftest",
        action="store_true",
        help="Exclude tests/conftest.py and pass --noconftest to pytest",
    )
    parser.add_argument(
        "--plugin",
        action="append",
        default=[],
        help="Explicitly enable a reviewed optional pytest plugin (e.g. pytest_asyncio)",
    )
    parser.add_argument(
        "--trace-plugins",
        action="store_true",
        help="Pass --trace-config to pytest to display loaded plugin identities",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Pass -q to pytest",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Pass -v to pytest",
    )
    parser.add_argument(
        "--temp-base",
        type=Path,
        default=None,
        help="Optional approved temporary base directory for disposable runner directory",
    )
    parser.add_argument(
        "--allow-browser-cache",
        action="store_true",
        help="Explicitly authorize the dedicated QA Playwright Chromium browser cache (..\\pw-browsers relative to repository parent)",
    )
    parser.add_argument(
        "--browser-cache",
        type=Path,
        default=None,
        help="Optional explicit browser cache path (must match the approved dedicated QA browser cache; requires --allow-browser-cache)",
    )
    args = parser.parse_args(argv)

    extra_pytest_args: list[str] = []
    if args.quiet:
        extra_pytest_args.append("-q")
    if args.verbose:
        extra_pytest_args.append("-v")

    result = run_isolated_qa(
        args.targets,
        temp_base=args.temp_base,
        plugins=args.plugin,
        noconftest=args.noconftest,
        trace_plugins=args.trace_plugins,
        pytest_args=extra_pytest_args,
        allow_browser_cache=args.allow_browser_cache,
        browser_cache_dir=args.browser_cache,
    )
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
