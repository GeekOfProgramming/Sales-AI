"""
sales_engine/db_runtime.py
Shared immutable database runtime configuration foundation (DB-FINAL-B5A).

Provides:
- `DatabaseRuntimeConfig`: Frozen, self-validating representation of one
  canonical primary Sales database identity, its explicit `ResolutionPolicy`,
  applicable immutable `protected_roots`, and canonical `repo_root`.
- `resolve_database_runtime_config`: Trusted composition-root initializer that
  delegates exclusively to `sales_engine.db_resolver.resolve_database_path`
  with zero SQLite connections, zero filesystem writes, and zero env mutation.
- `DatabaseRuntimeConfigHolder`: Explicit, thread-safe lifecycle container owned
  by a future application or CLI composition root (no uncontrolled global
  singleton, no public production reset, idempotent equivalent reuse, and
  fail-closed rejection of incompatible reinitialization).

Architectural constraints:
- Independent of FastAPI and `backend.*` (Sales Engine never imports Backend).
- Stores no credentials, secrets, or raw environment snapshots.
- Introduces no persistent activation environment flags.
- Absence of an active `DatabaseRuntimeConfig` (`None`) represents legacy
  inactive execution without collapsing legacy P1/P2/P3/P4 behavior.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import threading
from typing import Optional, Union

from sales_engine.db_resolver import (
    ENV_VAR_PRECEDENCE,
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
    enforce_protected_roots,
    resolve_database_path,
)

__all__ = [
    "DatabaseConfigurationDriftError",
    "DatabaseRuntimeConfig",
    "DatabaseRuntimeConfigHolder",
    "resolve_database_runtime_config",
]


class DatabaseConfigurationDriftError(DatabaseConfigurationConflictError):
    """Raised when runtime database targets, env vars, or policies drift from active config."""


def _canonicalize_directory_path(
    raw_path: Union[str, os.PathLike[str]],
    *,
    label: str,
) -> Path:
    if isinstance(raw_path, (bytes, bytearray)):
        raise TypeError(f"{label} must be str or PathLike[str], not {type(raw_path).__name__}")
    raw_str = os.fspath(raw_path)
    if not isinstance(raw_str, str) or not raw_str or not raw_str.strip():
        raise DatabaseResolutionError(f"{label} cannot be empty or whitespace-only.")
    if "\x00" in raw_str:
        raise DatabaseResolutionError(f"{label} contains an invalid NUL byte.")
    return Path(raw_str).resolve()


def _canonicalize_protected_roots(
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]],
) -> tuple[Path, ...]:
    if protected_roots is None:
        return ()
    if isinstance(protected_roots, (str, bytes, bytearray, os.PathLike)):
        raise TypeError("protected_roots must be a sequence of path-like entries, not a single path.")
    deduped: list[Path] = []
    seen: set[str] = set()
    for idx, entry in enumerate(protected_roots):
        canonical = _canonicalize_directory_path(entry, label=f"protected_roots[{idx}]")
        key = os.path.normcase(str(canonical))
        if key not in seen:
            seen.add(key)
            deduped.append(canonical)
    return tuple(deduped)


def _has_configured_primary_env(env_map: Mapping[str, str]) -> bool:
    if os.name == "nt":
        target_keys = {k.upper() for k in ENV_VAR_PRECEDENCE}
        return any(
            isinstance(k, str) and k.upper() in target_keys and v != ""
            for k, v in env_map.items()
        )
    return any(
        isinstance(k, str) and k in ENV_VAR_PRECEDENCE and v != ""
        for k, v in env_map.items()
    )


@dataclass(frozen=True)
class DatabaseRuntimeConfig:
    """
    Immutable, validated primary Sales database runtime configuration.

    Represents active runtime composition only; legacy inactive execution is
    represented by `None` rather than an inactive flag on this object.
    """

    policy: ResolutionPolicy
    canonical_db_path: Path
    protected_roots: tuple[Path, ...] = ()
    repo_root: Path = _DEFAULT_REPO_ROOT

    def __post_init__(self) -> None:
        if not isinstance(self.policy, ResolutionPolicy):
            raise TypeError(
                f"policy must be a ResolutionPolicy, not {type(self.policy).__name__}"
            )
        if not isinstance(self.repo_root, Path) or not self.repo_root.is_absolute():
            raise DatabaseResolutionError("repo_root must be an absolute Path.")
        if not isinstance(self.canonical_db_path, Path) or not self.canonical_db_path.is_absolute():
            raise DatabaseResolutionError("canonical_db_path must be an absolute Path.")
        if not isinstance(self.protected_roots, tuple):
            raise TypeError(
                f"protected_roots must be a tuple[Path, ...], not {type(self.protected_roots).__name__}"
            )
        for idx, root in enumerate(self.protected_roots):
            if not isinstance(root, Path) or not root.is_absolute():
                raise DatabaseResolutionError(
                    f"protected_roots[{idx}] must be an absolute Path."
                )

        # Re-validate invariants so direct construction cannot bypass resolver or safety checks
        validated = resolve_database_path(
            self.canonical_db_path,
            policy=self.policy,
            env={},
            allow_memory=False,
            repo_root=self.repo_root,
            relative_to_repo_root=(self.policy is not ResolutionPolicy.STRICT_EXPLICIT),
            protected_roots=self.protected_roots,
        )
        if os.path.normcase(str(validated)) != os.path.normcase(str(self.canonical_db_path)):
            raise DatabaseResolutionError(
                f"canonical_db_path '{self.canonical_db_path}' is not in canonical form "
                f"(expected '{validated}')."
            )

    @property
    def db_path_str(self) -> str:
        """Canonical absolute database path as a string for downstream injection."""
        return str(self.canonical_db_path)

    @property
    def normalized_identity(self) -> str:
        """OS-normalized canonical identity key for equivalence and drift checks."""
        return os.path.normcase(str(self.canonical_db_path))

    @property
    def is_centralized_operational(self) -> bool:
        """True only when explicitly configured with CENTRALIZED_OPERATIONAL."""
        return self.policy is ResolutionPolicy.CENTRALIZED_OPERATIONAL

    def is_equivalent_to(self, other: DatabaseRuntimeConfig) -> bool:
        """
        Return True iff both configs select the exact same policy, canonical
        database identity, repository root, and protected-root set.
        """
        if not isinstance(other, DatabaseRuntimeConfig):
            return False
        if self.policy is not other.policy:
            return False
        if self.normalized_identity != other.normalized_identity:
            return False
        if os.path.normcase(str(self.repo_root)) != os.path.normcase(str(other.repo_root)):
            return False
        self_roots = frozenset(os.path.normcase(str(p)) for p in self.protected_roots)
        other_roots = frozenset(os.path.normcase(str(p)) for p in other.protected_roots)
        return self_roots == other_roots

    def validate_consistency(
        self,
        *,
        db_path: Optional[Union[str, os.PathLike[str]]] = None,
        env: Optional[Mapping[str, str]] = None,
        policy: Optional[ResolutionPolicy] = None,
        protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    ) -> Path:
        """
        Verify that current environment variables, optional explicit target,
        optional policy expectation, and protected roots remain consistent
        with this immutable runtime configuration without mutating state.

        Accepts equivalent normalized targets (slashes, '..', case, or moved
        equivalent env-var spellings). Fails closed on changed physical targets,
        conflicting env values, invalid paths, protected-root violations, or
        incompatible policy changes.
        """
        if policy is not None:
            if not isinstance(policy, ResolutionPolicy):
                raise TypeError(
                    f"policy must be a ResolutionPolicy or None, not {type(policy).__name__}"
                )
            if policy is not self.policy:
                raise DatabaseConfigurationDriftError(
                    f"Runtime database policy drift: active policy is {self.policy.value!r}, "
                    f"requested {policy.value!r}."
                )

        extra_roots = _canonicalize_protected_roots(protected_roots)
        effective_roots = _canonicalize_protected_roots((*self.protected_roots, *extra_roots))
        env_map = os.environ if env is None else env
        if not isinstance(env_map, Mapping):
            raise TypeError(f"env must be a Mapping[str, str] or None, not {type(env_map).__name__}")

        if effective_roots:
            enforce_protected_roots(
                self.canonical_db_path,
                protected_roots=effective_roots,
                repo_root=self.repo_root,
                relative_to_repo_root=(self.policy is not ResolutionPolicy.STRICT_EXPLICIT),
                label="canonical_db_path",
            )

        if self.policy is ResolutionPolicy.LEGACY_COMPATIBLE:
            if db_path is not None:
                resolved_explicit = resolve_database_path(
                    db_path,
                    policy=ResolutionPolicy.LEGACY_COMPATIBLE,
                    env={},
                    allow_memory=False,
                    repo_root=self.repo_root,
                    relative_to_repo_root=True,
                    protected_roots=effective_roots,
                )
                if os.path.normcase(str(resolved_explicit)) != self.normalized_identity:
                    raise DatabaseConfigurationDriftError(
                        f"Explicit db_path '{resolved_explicit}' drifts from active runtime "
                        f"database '{self.canonical_db_path}'."
                    )
            if _has_configured_primary_env(env_map):
                resolved_env = resolve_database_path(
                    None,
                    policy=ResolutionPolicy.LEGACY_COMPATIBLE,
                    env=env_map,
                    allow_memory=False,
                    repo_root=self.repo_root,
                    relative_to_repo_root=True,
                    protected_roots=effective_roots,
                )
                if os.path.normcase(str(resolved_env)) != self.normalized_identity:
                    raise DatabaseConfigurationDriftError(
                        f"Configured environment target '{resolved_env}' drifts from active "
                        f"runtime database '{self.canonical_db_path}'."
                    )
            return self.canonical_db_path

        # Conflict-checked centralized policies (CENTRALIZED_OPERATIONAL, STRICT_EXPLICIT)
        candidate_explicit: Union[str, os.PathLike[str]] = (
            self.canonical_db_path if db_path is None else db_path
        )
        try:
            resolved = resolve_database_path(
                candidate_explicit,
                policy=self.policy,
                env=env_map,
                allow_memory=False,
                repo_root=self.repo_root,
                relative_to_repo_root=(self.policy is not ResolutionPolicy.STRICT_EXPLICIT),
                protected_roots=effective_roots,
            )
        except DatabaseConfigurationConflictError as exc:
            raise DatabaseConfigurationDriftError(str(exc)) from exc

        if os.path.normcase(str(resolved)) != self.normalized_identity:
            raise DatabaseConfigurationDriftError(
                f"Resolved database target '{resolved}' drifts from active runtime "
                f"database '{self.canonical_db_path}'."
            )
        return self.canonical_db_path


def resolve_database_runtime_config(
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    policy: ResolutionPolicy = ResolutionPolicy.CENTRALIZED_OPERATIONAL,
    env: Optional[Mapping[str, str]] = None,
    repo_root: Optional[Union[str, os.PathLike[str]]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> DatabaseRuntimeConfig:
    """
    Trusted composition-root initializer that validates primary Sales DB
    configuration via `sales_engine.db_resolver.resolve_database_path` and
    produces an immutable `DatabaseRuntimeConfig`.

    Performs zero SQLite connections, zero directory creation, zero schema
    initialization, and zero environment mutation.
    """
    if not isinstance(policy, ResolutionPolicy):
        raise TypeError(f"policy must be a ResolutionPolicy, not {type(policy).__name__}")

    canonical_repo_root = (
        _canonicalize_directory_path(repo_root, label="repo_root")
        if repo_root is not None
        else _DEFAULT_REPO_ROOT.resolve()
    )
    canonical_protected_roots = _canonicalize_protected_roots(protected_roots)

    resolved_path = resolve_database_path(
        db_path,
        policy=policy,
        env=env,
        allow_memory=False,
        repo_root=canonical_repo_root,
        relative_to_repo_root=(policy is not ResolutionPolicy.STRICT_EXPLICIT),
        protected_roots=canonical_protected_roots,
    )
    return DatabaseRuntimeConfig(
        policy=policy,
        canonical_db_path=Path(resolved_path),
        protected_roots=canonical_protected_roots,
        repo_root=canonical_repo_root,
    )


class DatabaseRuntimeConfigHolder:
    """
    Explicit, thread-safe lifecycle container for a single composition root's
    `DatabaseRuntimeConfig`.

    - Inactive (`active_config is None`) represents legacy execution.
    - `initialize` / `initialize_from_resolution` publish once atomically.
    - Equivalent reinitialization is idempotent and returns the active config.
    - Incompatible reinitialization fails closed with `DatabaseConfigurationConflictError`.
    - Failed initialization leaves zero partial state.
    - Intentionally provides no public `reset()` bypass for production code.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._config: Optional[DatabaseRuntimeConfig] = None

    @property
    def active_config(self) -> Optional[DatabaseRuntimeConfig]:
        with self._lock:
            return self._config

    @property
    def is_active(self) -> bool:
        return self.active_config is not None

    def initialize(self, config: DatabaseRuntimeConfig) -> DatabaseRuntimeConfig:
        if not isinstance(config, DatabaseRuntimeConfig):
            raise TypeError(
                f"config must be a DatabaseRuntimeConfig, not {type(config).__name__}"
            )
        with self._lock:
            if self._config is None:
                self._config = config
                return config
            if self._config.is_equivalent_to(config):
                return self._config
            raise DatabaseConfigurationConflictError(
                "DatabaseRuntimeConfigHolder already initialized for "
                f"({self._config.policy.value!r}, '{self._config.canonical_db_path}'); "
                f"cannot rebind to ({config.policy.value!r}, '{config.canonical_db_path}')."
            )

    def initialize_from_resolution(
        self,
        db_path: Optional[Union[str, os.PathLike[str]]] = None,
        *,
        policy: ResolutionPolicy = ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env: Optional[Mapping[str, str]] = None,
        repo_root: Optional[Union[str, os.PathLike[str]]] = None,
        protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    ) -> DatabaseRuntimeConfig:
        # Resolve & validate completely before acquiring lock or publishing state
        candidate = resolve_database_runtime_config(
            db_path=db_path,
            policy=policy,
            env=env,
            repo_root=repo_root,
            protected_roots=protected_roots,
        )
        return self.initialize(candidate)

    def validate_active(
        self,
        *,
        db_path: Optional[Union[str, os.PathLike[str]]] = None,
        env: Optional[Mapping[str, str]] = None,
        policy: Optional[ResolutionPolicy] = None,
        protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    ) -> Optional[Path]:
        config = self.active_config
        if config is None:
            return None
        return config.validate_consistency(
            db_path=db_path,
            env=env,
            policy=policy,
            protected_roots=protected_roots,
        )
