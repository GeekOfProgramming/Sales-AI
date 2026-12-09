"""
sales_engine/discovery_v2/strategy_profile.py
PHASE-02A-02: Versioned Strategic Discovery Profile Persistence.

Provides:
- DiscoveryStrategyProfile: owner-editable, versioned strategy contract
  reusing DiscoveryScope for markets, languages, relationship_types,
  opportunity_types, required_signals, and excluded_keywords.
- DiscoveryStrategyStore: additive, idempotent SQLite persistence with
  immutable version history and atomic active-version switching.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

DEFAULT_STRATEGY_ID = "pybim_strategic_discovery_v1"
DEFAULT_STRATEGY_NAME = "pyBIM Strategic Discovery V1"

REQUIRED_WEIGHT_DIMENSIONS: Tuple[str, ...] = (
    "service_industry_relevance",
    "bim_revit_digital_signals",
    "commercial_opportunity",
    "geographic_relevance",
    "project_technical_capacity",
    "business_contact_info",
)

DEFAULT_STRATEGY_WEIGHTS: Dict[str, int] = {
    "service_industry_relevance": 30,
    "bim_revit_digital_signals": 40,
    "commercial_opportunity": 20,
    "geographic_relevance": 0,
    "project_technical_capacity": 5,
    "business_contact_info": 5,
}

DEFAULT_TARGET_INDUSTRIES: List[str] = [
    "MEP Engineering",
    "Architecture",
    "Structural Engineering",
    "BIM Engineering",
    "General Contractors",
    "Infrastructure Engineering",
]

DEFAULT_ICP_PROFILES: Dict[str, Dict[str, Any]] = {
    "mep_engineering": {
        "label": "MEP & Plant Engineering Firms",
        "relationship_hypothesis": "potential_customer",
        "signals": ["progettazione impianti", "mep", "hvac", "termotecnica", "revit mep"],
    },
    "architecture": {
        "label": "Architecture Practices",
        "relationship_hypothesis": "potential_customer",
        "signals": ["studio di architettura", "progettazione architettonica", "architecture", "architektur"],
    },
    "structural_engineering": {
        "label": "Structural Engineering Firms",
        "relationship_hypothesis": "potential_customer",
        "signals": ["progettazione strutturale", "ingegneria strutture", "structural engineering", "tragwerksplanung"],
    },
    "general_contractors": {
        "label": "General Contractors & Design-Build",
        "relationship_hypothesis": "potential_customer",
        "signals": ["impresa di costruzioni", "general contractor", "appalti", "cantiere digitale"],
    },
    "infrastructure_engineering": {
        "label": "Infrastructure Engineering",
        "relationship_hypothesis": "potential_customer",
        "signals": ["infrastrutture", "civil engineering", "infraworks", "openbim", "ifc"],
    },
}

DEFAULT_PARTNER_PROFILES: Dict[str, Dict[str, Any]] = {
    "bim_engineering_partner": {
        "label": "BIM Consultancies & Digital Engineering Partners",
        "relationship_hypothesis": "technical_partner",
        "signals": ["bim", "revit", "dynamo", "pyrevit", "bim coordination", "modellazione bim", "cde"],
    },
}

DEFAULT_SPECIALIZATION_SIGNALS: Dict[str, List[str]] = {
    "bim_revit": [
        "bim", "revit", "revit mep", "autodesk revit", "navisworks", "ifc", "openbim",
        "modellazione bim", "coordinamento bim", "bim management", "clash detection",
        "building information modeling", "scan to bim",
    ],
    "automation_digital": [
        "dynamo", "pyrevit", "revit api", "c# revit", "bim automation",
        "automazione digitale", "computational design", "grasshopper",
        "digital engineering", "ingegneria digitale",
    ],
    "mep_structural_arch": [
        "progettazione impianti", "mep", "hvac", "termotecnica",
        "progettazione strutturale", "ingegneria strutture",
        "progettazione architettonica", "studio di architettura",
        "societa di ingegneria", "general contractor",
    ],
}

DEFAULT_NEGATIVE_KEYWORDS: List[str] = [
    "corso bim",
    "master bim",
    "universita",
    "formazione professionale",
    "software reseller",
]

REQUIRED_THRESHOLD_BANDS: Tuple[str, ...] = (
    "low_observed_fit",
    "medium_fit",
    "high_fit",
    "excellent_fit",
)

DEFAULT_CLASSIFICATION_THRESHOLDS: Dict[str, Dict[str, int]] = {
    "excellent_fit": {"min": 80, "max": 100},
    "high_fit": {"min": 65, "max": 79},
    "medium_fit": {"min": 40, "max": 64},
    "low_observed_fit": {"min": 0, "max": 39},
}


@dataclass
class DiscoveryStrategyProfile:
    """
    Versioned, owner-editable Strategic Discovery Profile.
    Reuses DiscoveryScope for markets, languages, relationship_types,
    opportunity_types, required_signals, and excluded_keywords.
    """

    strategy_id: str = DEFAULT_STRATEGY_ID
    strategy_name: str = DEFAULT_STRATEGY_NAME
    version: int = 1
    is_active: bool = True
    updated_by: str = "system"
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    scope_id: Optional[str] = None
    target_industries: List[str] = field(default_factory=lambda: list(DEFAULT_TARGET_INDUSTRIES))
    icp_profiles: Dict[str, Dict[str, Any]] = field(
        default_factory=lambda: json.loads(json.dumps(DEFAULT_ICP_PROFILES))
    )
    partner_profiles: Dict[str, Dict[str, Any]] = field(
        default_factory=lambda: json.loads(json.dumps(DEFAULT_PARTNER_PROFILES))
    )
    specialization_signals: Dict[str, List[str]] = field(
        default_factory=lambda: json.loads(json.dumps(DEFAULT_SPECIALIZATION_SIGNALS))
    )
    negative_keywords: List[str] = field(default_factory=lambda: list(DEFAULT_NEGATIVE_KEYWORDS))
    weights: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_STRATEGY_WEIGHTS))
    classification_thresholds: Dict[str, Dict[str, int]] = field(
        default_factory=lambda: json.loads(json.dumps(DEFAULT_CLASSIFICATION_THRESHOLDS))
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DiscoveryStrategyProfile":
        known = {
            "strategy_id", "strategy_name", "version", "is_active", "updated_by",
            "updated_at", "scope_id", "target_industries", "icp_profiles",
            "partner_profiles", "specialization_signals", "negative_keywords",
            "weights", "classification_thresholds",
        }
        return cls(**{k: v for k, v in data.items() if k in known})


def validate_strategy_profile(
    profile: DiscoveryStrategyProfile,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> List[str]:
    """Validate strategy identity, version, weights, thresholds, and scope reference."""
    errors: List[str] = []

    if not isinstance(profile.strategy_id, str) or not profile.strategy_id.strip():
        errors.append("strategy_id must be a non-empty string")
    if not isinstance(profile.strategy_name, str) or not profile.strategy_name.strip():
        errors.append("strategy_name must be a non-empty string")
    if isinstance(profile.version, bool) or not isinstance(profile.version, int) or profile.version < 1:
        errors.append("version must be an integer >= 1")

    # Weights validation
    if not isinstance(profile.weights, dict):
        errors.append("weights must be a dictionary")
    else:
        missing = [d for d in REQUIRED_WEIGHT_DIMENSIONS if d not in profile.weights]
        extra = [d for d in profile.weights if d not in REQUIRED_WEIGHT_DIMENSIONS]
        if missing:
            errors.append(f"Missing weight dimensions: {', '.join(missing)}")
        if extra:
            errors.append(f"Unknown weight dimensions: {', '.join(extra)}")
        if not missing and not extra:
            total = 0
            for dim in REQUIRED_WEIGHT_DIMENSIONS:
                val = profile.weights[dim]
                if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 100:
                    errors.append(f"Weight '{dim}' must be an integer from 0 to 100 (got {val!r})")
                else:
                    total += val
            if not any("Weight '" in e for e in errors) and total != 100:
                errors.append(f"Weights must sum to exactly 100 (got {total})")

    # Thresholds validation
    th = profile.classification_thresholds
    if not isinstance(th, dict):
        errors.append("classification_thresholds must be a dictionary")
    else:
        missing_bands = [b for b in REQUIRED_THRESHOLD_BANDS if b not in th]
        if missing_bands:
            errors.append(f"Missing classification threshold bands: {', '.join(missing_bands)}")
        else:
            prev_max = -1
            for band in REQUIRED_THRESHOLD_BANDS:
                cfg = th.get(band)
                if not isinstance(cfg, dict) or "min" not in cfg or "max" not in cfg:
                    errors.append(f"Threshold band '{band}' must define 'min' and 'max'")
                    continue
                lo, hi = cfg["min"], cfg["max"]
                if (
                    isinstance(lo, bool) or not isinstance(lo, int)
                    or isinstance(hi, bool) or not isinstance(hi, int)
                    or lo < 0 or hi > 100 or lo > hi
                ):
                    errors.append(f"Threshold band '{band}' must have integer 0 <= min <= max <= 100")
                    continue
                if lo != prev_max + 1:
                    errors.append(f"Threshold band '{band}' must be contiguous (expected min={prev_max + 1}, got {lo})")
                prev_max = hi
            if prev_max != 100 and not any("Threshold band" in e for e in errors):
                errors.append(f"Threshold bands must cover 0..100 (ended at {prev_max})")

    if profile.scope_id is not None:
        if not isinstance(profile.scope_id, str) or not profile.scope_id.strip():
            errors.append("scope_id must be a non-empty string when provided")
        elif conn is not None:
            has_scopes = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_scopes';"
            ).fetchone()
            if has_scopes:
                row = conn.execute(
                    "SELECT 1 FROM discovery_scopes WHERE scope_id = ? LIMIT 1;",
                    (profile.scope_id.strip(),),
                ).fetchone()
                if not row:
                    errors.append(f"Referenced DiscoveryScope '{profile.scope_id}' not found")

    return errors


class DiscoveryStrategyStore:
    """Additive, idempotent SQLite persistence for versioned DiscoveryStrategyProfile."""

    def __init__(self, db_path: Union[str, os.PathLike[str]]):
        self.db_path = os.fspath(db_path)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_strategy_profiles (
                    strategy_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    strategy_name TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    scope_id TEXT,
                    target_industries_json TEXT NOT NULL,
                    icp_profiles_json TEXT NOT NULL,
                    partner_profiles_json TEXT NOT NULL,
                    specialization_signals_json TEXT NOT NULL,
                    negative_keywords_json TEXT NOT NULL,
                    weights_json TEXT NOT NULL,
                    classification_thresholds_json TEXT NOT NULL,
                    PRIMARY KEY (strategy_id, version)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dsp_active ON discovery_strategy_profiles(is_active, strategy_id, version DESC);"
            )

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> DiscoveryStrategyProfile:
        return DiscoveryStrategyProfile(
            strategy_id=row["strategy_id"],
            strategy_name=row["strategy_name"],
            version=int(row["version"]),
            is_active=bool(row["is_active"]),
            updated_by=row["updated_by"],
            updated_at=row["updated_at"],
            scope_id=row["scope_id"],
            target_industries=json.loads(row["target_industries_json"] or "[]"),
            icp_profiles=json.loads(row["icp_profiles_json"] or "{}"),
            partner_profiles=json.loads(row["partner_profiles_json"] or "{}"),
            specialization_signals=json.loads(row["specialization_signals_json"] or "{}"),
            negative_keywords=json.loads(row["negative_keywords_json"] or "[]"),
            weights=json.loads(row["weights_json"] or "{}"),
            classification_thresholds=json.loads(row["classification_thresholds_json"] or "{}"),
        )

    def ensure_default_profile(self, *, scope_id: Optional[str] = None) -> DiscoveryStrategyProfile:
        """Idempotently create 'pyBIM Strategic Discovery V1' if absent."""
        with self._get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? ORDER BY version DESC LIMIT 1;",
                (DEFAULT_STRATEGY_ID,),
            ).fetchone()
            if existing:
                active = conn.execute(
                    "SELECT * FROM discovery_strategy_profiles WHERE is_active = 1 ORDER BY version DESC LIMIT 1;"
                ).fetchone()
                return self._row_to_profile(active or existing)

            has_any_active = conn.execute(
                "SELECT 1 FROM discovery_strategy_profiles WHERE is_active = 1 LIMIT 1;"
            ).fetchone()
            default_prof = DiscoveryStrategyProfile(
                strategy_id=DEFAULT_STRATEGY_ID,
                strategy_name=DEFAULT_STRATEGY_NAME,
                version=1,
                is_active=not bool(has_any_active),
                updated_by="system",
                scope_id=scope_id,
            )
            errs = validate_strategy_profile(default_prof, conn=conn)
            if errs:
                raise ValueError("; ".join(errs))
            self._insert_profile_conn(conn, default_prof)
            return default_prof

    @staticmethod
    def _insert_profile_conn(conn: sqlite3.Connection, p: DiscoveryStrategyProfile) -> None:
        conn.execute(
            """
            INSERT INTO discovery_strategy_profiles (
                strategy_id, version, strategy_name, is_active, updated_by, updated_at,
                scope_id, target_industries_json, icp_profiles_json, partner_profiles_json,
                specialization_signals_json, negative_keywords_json, weights_json,
                classification_thresholds_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                p.strategy_id,
                p.version,
                p.strategy_name,
                1 if p.is_active else 0,
                p.updated_by,
                p.updated_at,
                p.scope_id,
                json.dumps(p.target_industries, ensure_ascii=False),
                json.dumps(p.icp_profiles, ensure_ascii=False),
                json.dumps(p.partner_profiles, ensure_ascii=False),
                json.dumps(p.specialization_signals, ensure_ascii=False),
                json.dumps(p.negative_keywords, ensure_ascii=False),
                json.dumps(p.weights, ensure_ascii=False),
                json.dumps(p.classification_thresholds, ensure_ascii=False),
            ),
        )

    def get_active_strategy(self, strategy_id: Optional[str] = None) -> Optional[DiscoveryStrategyProfile]:
        with self._get_connection() as conn:
            if strategy_id:
                row = conn.execute(
                    "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? AND is_active = 1 ORDER BY version DESC LIMIT 1;",
                    (strategy_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM discovery_strategy_profiles WHERE is_active = 1 ORDER BY updated_at DESC, version DESC LIMIT 1;"
                ).fetchone()
            return self._row_to_profile(row) if row else None

    def get_version(self, strategy_id: str, version: int) -> Optional[DiscoveryStrategyProfile]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? AND version = ? LIMIT 1;",
                (strategy_id, version),
            ).fetchone()
            return self._row_to_profile(row) if row else None

    def list_versions(self, strategy_id: str) -> List[DiscoveryStrategyProfile]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? ORDER BY version DESC;",
                (strategy_id,),
            ).fetchall()
            return [self._row_to_profile(r) for r in rows]

    def update_strategy(
        self,
        strategy_id: str,
        updates: Dict[str, Any],
        *,
        updated_by: str = "owner",
        activate: bool = True,
    ) -> DiscoveryStrategyProfile:
        """Create a new immutable version of strategy_id; rejects invalid updates without mutating active state."""
        with self._get_connection() as conn:
            latest_row = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? ORDER BY version DESC LIMIT 1;",
                (strategy_id,),
            ).fetchone()
            if not latest_row:
                raise KeyError(f"DiscoveryStrategyProfile '{strategy_id}' not found")

            base = self._row_to_profile(latest_row)
            d = base.to_dict()
            for k, v in updates.items():
                if k in d and k not in ("strategy_id", "version", "is_active", "updated_at", "updated_by"):
                    d[k] = v
            d["version"] = base.version + 1
            d["updated_by"] = updated_by or "owner"
            d["updated_at"] = datetime.now(timezone.utc).isoformat()
            d["is_active"] = bool(activate)

            candidate = DiscoveryStrategyProfile.from_dict(d)
            errs = validate_strategy_profile(candidate, conn=conn)
            if errs:
                raise ValueError("; ".join(errs))

            if activate:
                conn.execute("UPDATE discovery_strategy_profiles SET is_active = 0 WHERE is_active = 1;")
            self._insert_profile_conn(conn, candidate)
            return candidate

    def activate_version(self, strategy_id: str, version: int, *, updated_by: str = "owner") -> DiscoveryStrategyProfile:
        """Activate an existing historical version atomically without altering its immutable fields."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? AND version = ? LIMIT 1;",
                (strategy_id, version),
            ).fetchone()
            if not row:
                raise KeyError(f"DiscoveryStrategyProfile '{strategy_id}' v{version} not found")
            conn.execute("UPDATE discovery_strategy_profiles SET is_active = 0 WHERE is_active = 1;")
            conn.execute(
                "UPDATE discovery_strategy_profiles SET is_active = 1 WHERE strategy_id = ? AND version = ?;",
                (strategy_id, version),
            )
            activated = conn.execute(
                "SELECT * FROM discovery_strategy_profiles WHERE strategy_id = ? AND version = ? LIMIT 1;",
                (strategy_id, version),
            ).fetchone()
            return self._row_to_profile(activated)
