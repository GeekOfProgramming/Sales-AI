"""
Coordinated 4-database manual backup, verification, and safe restore engine (PHASE-02-STAB-05A).

Covers the four authoritative Sales-AI SQLite databases:
  - sales_outreach.db
  - research_cache.sqlite3
  - llm_usage.db
  - pybim_knowledge.sqlite3

Uses SQLite's online backup API (`src_conn.backup(dst_conn)`) over read-only URI
connections so WAL-mode committed transactions are captured without forcing source
checkpoints or mutating source databases.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sales_engine.knowledge.store import resolve_knowledge_db_path

MANIFEST_SCHEMA_VERSION = "2.0"
REQUIRED_DB_KEYS = ("sales_outreach", "research_cache", "llm_usage", "pybim_knowledge")

ESSENTIAL_TABLES: Dict[str, Tuple[str, ...]] = {
    "sales_outreach": (
        "candidate_companies",
        "lead_register_records",
        "historical_sent_emails",
        "mailbox_drafts",
        "discovery_ai_authorizations",
        "discovery_ai_reservations",
    ),
    "research_cache": (
        "research_snapshots",
        "company_qualification_assessments",
        "research_budget_cycles",
        "research_attempt_reservations",
        "provider_account_configs",
        "provider_quota_usage_events",
    ),
    "llm_usage": ("llm_reservations",),
    "pybim_knowledge": ("pybim_knowledge_snapshots", "pybim_services"),
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_safe_relpath(rel: str) -> bool:
    if not rel or os.path.isabs(rel):
        return False
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False
    return True


def _get_git_commit(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "UNKNOWN"


def resolve_authoritative_database_inventory(
    *,
    repo_root: Optional[Path] = None,
    sales_db_path: Optional[str | Path] = None,
    research_db_path: Optional[str | Path] = None,
    llm_db_path: Optional[str | Path] = None,
    knowledge_db_path: Optional[str | Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Resolve all four authoritative database paths without creating missing files.
    Distinguishes OK, EMPTY, MISSING, and UNAVAILABLE.
    """
    root = repo_root or Path(__file__).resolve().parent.parent.parent
    sales_p = Path(
        sales_db_path
        or (os.environ.get("SALES_OUTREACH_DB") or "").strip()
        or (root / "data" / "sales_outreach.db")
    )
    research_p = Path(
        research_db_path
        or (os.environ.get("SALESAI_RESEARCH_CACHE_DB") or "").strip()
        or (sales_p.parent / "research_snapshots" / "research_cache.sqlite3")
    )
    llm_p = Path(
        llm_db_path
        or (os.environ.get("SALESAI_LLM_USAGE_DB") or "").strip()
        or (sales_p.parent / "llm_usage.db")
    )
    knowledge_p = resolve_knowledge_db_path(
        db_path=knowledge_db_path,
        sales_db_path=sales_p,
    )

    targets = {
        "sales_outreach": (sales_p, "sales_outreach.db"),
        "research_cache": (research_p, "research_snapshots/research_cache.sqlite3"),
        "llm_usage": (llm_p, "llm_usage.db"),
        "pybim_knowledge": (knowledge_p, "pybim_knowledge.sqlite3"),
    }

    inventory: Dict[str, Dict[str, Any]] = {}
    for key, (p, rel_name) in targets.items():
        if not p.exists():
            status = "MISSING"
            size = 0
        elif not p.is_file():
            status = "UNAVAILABLE"
            size = 0
        else:
            try:
                size = p.stat().st_size
                status = "EMPTY" if size == 0 else "OK"
            except OSError:
                status = "UNAVAILABLE"
                size = 0
        inventory[key] = {
            "logical_id": key,
            "source_path": str(p),
            "relative_filename": rel_name,
            "status": status,
            "size_bytes": size,
        }
    return inventory


def _inspect_sqlite_db(db_path: Path, logical_id: str) -> Dict[str, Any]:
    """Read-only SQLite integrity, foreign-key, schema version, and table counts."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        ic_row = conn.execute("PRAGMA integrity_check;").fetchone()
        integrity = ic_row[0] if ic_row else "unknown"
        fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
        uv_row = conn.execute("PRAGMA user_version;").fetchone()
        user_version = int(uv_row[0]) if uv_row else 0
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        ]
        counts: Dict[str, int] = {}
        for t in ESSENTIAL_TABLES.get(logical_id, ()):
            if t in tables:
                counts[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}";').fetchone()[0])
        return {
            "integrity_check": integrity,
            "fk_errors": len(fk_rows),
            "user_version": user_version,
            "total_tables": len(tables),
            "essential_table_counts": counts,
        }
    finally:
        conn.close()


def create_coordinated_recovery_set(
    *,
    dest_root: Optional[str | Path] = None,
    repo_root: Optional[Path] = None,
    sales_db_path: Optional[str | Path] = None,
    research_db_path: Optional[str | Path] = None,
    llm_db_path: Optional[str | Path] = None,
    knowledge_db_path: Optional[str | Path] = None,
    mode: str = "manual",
    quiescence_verified: bool = False,
    quiescence_evidence: Optional[Dict[str, Any]] = None,
    actor: str = "operator",
) -> Dict[str, Any]:
    """
    Create a coordinated 4-database recovery set in a staging folder, verify all
    snapshots, and publish COMPLETE only on full success.
    """
    root = repo_root or Path(__file__).resolve().parent.parent.parent
    inventory = resolve_authoritative_database_inventory(
        repo_root=root,
        sales_db_path=sales_db_path,
        research_db_path=research_db_path,
        llm_db_path=llm_db_path,
        knowledge_db_path=knowledge_db_path,
    )
    base_dest = Path(dest_root) if dest_root is not None else (Path(inventory["sales_outreach"]["source_path"]).parent / "backups" / "recovery_sets")
    base_dest.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    ts_str = now_utc.strftime("%Y%m%d_%H%M%S")
    rec_id = f"recset_{ts_str}_{uuid.uuid4().hex[:6]}"
    staging_dir = base_dest / f".staging_{rec_id}"
    final_dir = base_dest / rec_id
    incomplete_dir = base_dest / f".incomplete_{rec_id}"

    # Do not accept an unverified caller boolean flag or arbitrary dict as proof of write quiescence.
    ev = quiescence_evidence or {}
    ts_ok = False
    raw_ts = str(ev.get("verified_at_utc") or "").strip()
    if raw_ts:
        try:
            datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            ts_ok = True
        except ValueError:
            ts_ok = False

    evidence_valid = (
        bool(quiescence_verified)
        and isinstance(ev, dict)
        and ev.get("server_stopped") is True
        and ev.get("no_active_writers") is True
        and ev.get("process_check_passed") is True
        and bool(str(ev.get("verified_by") or "").strip())
        and ts_ok
    )
    if evidence_valid:
        # Probe each existing SQLite DB for active write locks; any lock downgrades to ONLINE_BEST_EFFORT.
        for key in REQUIRED_DB_KEYS:
            src_p = Path(inventory[key]["source_path"])
            if src_p.is_file():
                try:
                    probe = sqlite3.connect(str(src_p), timeout=0.05)
                    try:
                        probe.execute("BEGIN IMMEDIATE;")
                        probe.execute("ROLLBACK;")
                    finally:
                        probe.close()
                except sqlite3.Error:
                    evidence_valid = False
                    break

    consistency_cls = "VERIFIED_QUIESCENT" if evidence_valid else "ONLINE_BEST_EFFORT"
    consistency_note = (
        "Write quiescence verified with process/writer evidence and lock probe prior to snapshot."
        if evidence_valid
        else "Online best-effort snapshot across independent SQLite files; cross-database atomic point-in-time consistency is not guaranteed while writers may be active."
    )

    manifest: Dict[str, Any] = {
        "recovery_set_id": rec_id,
        "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
        "created_at_utc": now_utc.isoformat(),
        "git_commit": _get_git_commit(root),
        "backup_mode": mode,
        "actor": actor,
        "completeness_status": "INCOMPLETE",
        "consistency_classification": consistency_cls,
        "consistency_note": consistency_note,
        "databases": {},
        "failure_details": [],
    }

    failures: List[str] = []
    for key in REQUIRED_DB_KEYS:
        info = inventory[key]
        if info["status"] != "OK":
            failures.append(f"{key}: source status is {info['status']} ({info['source_path']})")

    if failures:
        manifest["failure_details"] = failures
        incomplete_dir.mkdir(parents=True, exist_ok=True)
        (incomplete_dir / "recovery_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return {
            "success": False,
            "recovery_set_id": rec_id,
            "completeness_status": "INCOMPLETE",
            "consistency_classification": consistency_cls,
            "diagnostic_dir": str(incomplete_dir),
            "failure_details": failures,
            "manifest": manifest,
        }

    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        for key in REQUIRED_DB_KEYS:
            info = inventory[key]
            src_p = Path(info["source_path"])
            rel_p = info["relative_filename"]
            dst_p = staging_dir / rel_p
            dst_p.parent.mkdir(parents=True, exist_ok=True)

            src_conn = sqlite3.connect(f"file:{src_p}?mode=ro", uri=True, timeout=30.0)
            dst_conn = sqlite3.connect(str(dst_p), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

            snap_meta = _inspect_sqlite_db(dst_p, key)
            if snap_meta["integrity_check"] != "ok" or snap_meta["fk_errors"] != 0:
                raise RuntimeError(
                    f"{key} snapshot failed validation: integrity={snap_meta['integrity_check']}, fk_errors={snap_meta['fk_errors']}"
                )

            manifest["databases"][key] = {
                "logical_id": key,
                "source_path": str(src_p),
                "relative_filename": rel_p,
                "size_bytes": dst_p.stat().st_size,
                "sha256": _sha256_file(dst_p),
                "integrity_check": snap_meta["integrity_check"],
                "fk_errors": snap_meta["fk_errors"],
                "schema_user_version": snap_meta["user_version"],
                "total_tables": snap_meta["total_tables"],
                "essential_table_counts": snap_meta["essential_table_counts"],
            }

        manifest["completeness_status"] = "COMPLETE"
        (staging_dir / "recovery_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if final_dir.exists():
            raise RuntimeError(f"Recovery set destination already exists: {final_dir}")
        staging_dir.rename(final_dir)
        return {
            "success": True,
            "recovery_set_id": rec_id,
            "recovery_set_dir": str(final_dir),
            "completeness_status": "COMPLETE",
            "consistency_classification": consistency_cls,
            "manifest": manifest,
        }
    except Exception as exc:
        failures.append(str(exc))
        manifest["completeness_status"] = "FAILED"
        manifest["failure_details"] = failures
        incomplete_dir.mkdir(parents=True, exist_ok=True)
        (incomplete_dir / "recovery_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        return {
            "success": False,
            "recovery_set_id": rec_id,
            "completeness_status": "FAILED",
            "consistency_classification": consistency_cls,
            "diagnostic_dir": str(incomplete_dir),
            "failure_details": failures,
            "manifest": manifest,
        }


def verify_recovery_set(set_dir: str | Path) -> Dict[str, Any]:
    """
    Verify a coordinated recovery set: manifest schema, completeness, safe paths,
    file sizes, SHA256 checksums, SQLite integrity_check, and foreign_key_check.
    """
    sdir = Path(set_dir)
    manifest_p = sdir / "recovery_manifest.json"
    if not manifest_p.is_file():
        return {"success": False, "errors": [f"Missing recovery_manifest.json in {sdir}"]}

    try:
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"success": False, "errors": [f"Invalid manifest JSON: {exc}"]}

    errors: List[str] = []
    if manifest.get("manifest_schema_version") != MANIFEST_SCHEMA_VERSION:
        errors.append(f"Unsupported manifest_schema_version: {manifest.get('manifest_schema_version')}")
    if manifest.get("completeness_status") != "COMPLETE":
        errors.append(f"Recovery set completeness_status is '{manifest.get('completeness_status')}', expected 'COMPLETE'.")

    dbs = manifest.get("databases") or {}
    for req_key in REQUIRED_DB_KEYS:
        if req_key not in dbs:
            errors.append(f"Missing required database entry '{req_key}' in manifest.")

    for key, entry in dbs.items():
        rel = entry.get("relative_filename") or ""
        if not _is_safe_relpath(rel):
            errors.append(f"{key}: unsafe relative_filename '{rel}'")
            continue
        fp = (sdir / rel).resolve()
        try:
            fp.relative_to(sdir.resolve())
        except ValueError:
            errors.append(f"{key}: path escapes recovery set directory '{rel}'")
            continue
        if not fp.is_file():
            errors.append(f"{key}: missing snapshot file '{rel}'")
            continue
        actual_size = fp.stat().st_size
        if actual_size != entry.get("size_bytes"):
            errors.append(f"{key}: size mismatch (expected {entry.get('size_bytes')}, got {actual_size})")
            continue
        actual_sha = _sha256_file(fp)
        if actual_sha != entry.get("sha256"):
            errors.append(f"{key}: SHA256 mismatch (expected {entry.get('sha256')}, got {actual_sha})")
            continue
        try:
            meta = _inspect_sqlite_db(fp, key)
            if meta["integrity_check"] != "ok":
                errors.append(f"{key}: SQLite integrity_check={meta['integrity_check']}")
            if meta["fk_errors"] != 0:
                errors.append(f"{key}: SQLite foreign_key_check={meta['fk_errors']} errors")
        except Exception as exc:
            errors.append(f"{key}: SQLite inspection failed: {exc}")

    return {
        "success": len(errors) == 0,
        "recovery_set_id": manifest.get("recovery_set_id"),
        "completeness_status": manifest.get("completeness_status"),
        "consistency_classification": manifest.get("consistency_classification"),
        "errors": errors,
        "manifest": manifest,
    }


def restore_recovery_set(
    set_dir: str | Path,
    dest_dir: str | Path,
    *,
    allow_operational_target: bool = False,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """
    Verify and restore all four databases from a COMPLETE recovery set into dest_dir.
    Rejects operational targets unless allow_operational_target=True.
    """
    ver = verify_recovery_set(set_dir)
    if not ver["success"]:
        return {"success": False, "errors": ["Verification failed before restore:"] + ver["errors"]}

    sdir = Path(set_dir)
    ddir = Path(dest_dir).resolve()

    # Reject Operations data roots during testing/rehearsal
    if not allow_operational_target:
        ddir_str = str(ddir).lower()
        if "sales-ai\\salesai\\data" in ddir_str or "sales-ai/salesai/data" in ddir_str:
            return {"success": False, "errors": [f"Refusing to restore into operational directory: {ddir}"]}
        env_so = (os.environ.get("SALES_OUTREACH_DB") or "").strip()
        if env_so and Path(env_so).resolve().parent == ddir:
            return {"success": False, "errors": [f"Refusing to restore into active SALES_OUTREACH_DB directory: {ddir}"]}

    if ddir.exists() and any(ddir.iterdir()) and not overwrite:
        return {"success": False, "errors": [f"Destination directory is not empty: {ddir}"]}

    ddir.mkdir(parents=True, exist_ok=True)
    manifest = ver["manifest"]
    restored: Dict[str, Any] = {}
    errors: List[str] = []

    for key, entry in manifest["databases"].items():
        rel = entry["relative_filename"]
        if not _is_safe_relpath(rel):
            errors.append(f"{key}: unsafe relative path '{rel}'")
            continue
        src_fp = sdir / rel
        dst_fp = (ddir / rel).resolve()
        try:
            dst_fp.relative_to(ddir)
        except ValueError:
            errors.append(f"{key}: destination path escapes dest_dir")
            continue
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_fp, dst_fp)

        if _sha256_file(dst_fp) != entry["sha256"]:
            errors.append(f"{key}: restored SHA256 mismatch")
            continue
        meta = _inspect_sqlite_db(dst_fp, key)
        if meta["integrity_check"] != "ok" or meta["fk_errors"] != 0:
            errors.append(f"{key}: restored SQLite check failed")
            continue
        if meta["essential_table_counts"] != entry.get("essential_table_counts"):
            errors.append(f"{key}: restored table counts mismatch")
            continue
        restored[key] = {
            "restored_path": str(dst_fp),
            "sha256": entry["sha256"],
            "essential_table_counts": meta["essential_table_counts"],
        }

    return {
        "success": len(errors) == 0,
        "recovery_set_id": manifest.get("recovery_set_id"),
        "restored_dir": str(ddir),
        "restored_databases": restored,
        "errors": errors,
    }


def list_backups_and_recovery_sets(backups_dir: str | Path) -> Dict[str, Any]:
    """List coordinated recovery sets separately from legacy single-DB backups."""
    bdir = Path(backups_dir)
    complete_sets: List[Dict[str, Any]] = []
    incomplete_sets: List[Dict[str, Any]] = []
    legacy_partial: List[Dict[str, Any]] = []

    rec_root = bdir / "recovery_sets"
    if rec_root.is_dir():
        for child in sorted(rec_root.iterdir()):
            if not child.is_dir():
                continue
            mf = child / "recovery_manifest.json"
            if mf.is_file():
                try:
                    m = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    m = {}
                item = {
                    "path": str(child),
                    "recovery_set_id": m.get("recovery_set_id", child.name),
                    "completeness_status": m.get("completeness_status", "UNKNOWN"),
                    "consistency_classification": m.get("consistency_classification", "UNKNOWN"),
                    "created_at_utc": m.get("created_at_utc", "UNKNOWN"),
                }
                if item["completeness_status"] == "COMPLETE" and not child.name.startswith(".incomplete_"):
                    complete_sets.append(item)
                else:
                    incomplete_sets.append(item)

    if bdir.is_dir():
        for f in sorted(bdir.rglob("*.db")):
            if "recovery_sets" in f.parts:
                continue
            legacy_partial.append({
                "path": str(f),
                "classification": "LEGACY PARTIAL BACKUP",
                "size_bytes": f.stat().st_size,
            })

    return {
        "complete_recovery_sets": complete_sets,
        "incomplete_recovery_sets": incomplete_sets,
        "legacy_partial_backups": legacy_partial,
    }
