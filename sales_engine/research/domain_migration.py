"""
sales_engine/research/domain_migration.py
PHASE-02B-03: Deterministic Canonical Domain Resolution, Verified Website
Migration Contract, Alias Governance, and Collision-Safe Persistence.

Security & Governance invariants:
- No naive suffix matching; safe hostname + registrable domain comparison.
- Cross-domain redirects NEVER auto-expand crawler scope or auto-merge companies.
- Operator approval is mandatory and can NEVER override network-level SSRF guards.
- Stable candidate_id, historical URLs, approved official_website, DNC/exclusions,
  snapshots, checkpoints, and cumulative research budget cycles are preserved.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sales_engine.research.lead_researcher import SSRFValidationError, validate_public_url


# Common multi-part public suffixes for deterministic registrable domain extraction
# without external network PSL downloads.
_MULTI_PART_PUBLIC_SUFFIXES: Set[str] = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.nz", "org.nz", "govt.nz",
    "com.br", "org.br", "net.br", "gov.br",
    "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp",
    "com.fr", "asso.fr", "gouv.fr",
    "com.es", "org.es", "gob.es",
    "gov.it", "edu.it",
    "co.in", "org.in", "gov.in",
    "com.mx", "org.mx", "gob.mx",
    "com.sg", "com.hk", "com.cn", "com.tw", "co.kr", "co.za", "co.il",
}

_ALLOWED_HTTP_PORTS = frozenset({80, 443})
_VALID_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?$")

STRONG_EVIDENCE_TYPES = frozenset({
    "PERMANENT_REDIRECT",
    "LEGAL_REGISTRATION_ID_MATCH",
    "VAT_ID_MATCH",
    "EXISTING_APPROVED_RECORD_MATCH",
    "OFFICIAL_WEBSITE_REFERENCE",
})

WEAK_EVIDENCE_TYPES = frozenset({
    "COMPANY_NAME_MATCH",
    "ADDRESS_MATCH",
    "BRANDING_MATCH",
    "CONTACT_INFO_MATCH",
})

CONTRADICTION_EVIDENCE_TYPES = frozenset({
    "LEGAL_REGISTRATION_ID_CONFLICT",
    "VAT_ID_CONFLICT",
    "LEGAL_ENTITY_CONFLICT",
    "UNRELATED_OWNER",
})


class MigrationStatus(str, Enum):
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REVOKED = "REVOKED"
    COLLISION_PENDING = "COLLISION_PENDING"


class AliasRole(str, Enum):
    PRIMARY_REGISTERED = "PRIMARY_REGISTERED"
    ACTIVE_CANONICAL = "ACTIVE_CANONICAL"
    HISTORICAL_ALIAS = "HISTORICAL_ALIAS"


# ---------------------------------------------------------------------------
# 1. Deterministic Hostname & Registrable Domain Resolution
# ---------------------------------------------------------------------------

def normalize_hostname(host_or_url: Optional[str]) -> Optional[str]:
    """
    Strictly normalize a hostname or URL to ASCII punycode lowercase hostname.
    Rejects unsafe schemes, embedded userinfo, non-80/443 ports, IP literals,
    whitespace/control chars, and malformed labels.
    """
    if not host_or_url or not isinstance(host_or_url, str):
        return None
    raw = host_or_url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None

    candidate_url = raw if "://" in raw else f"https://{raw}"
    try:
        parsed = urllib.parse.urlsplit(candidate_url)
    except Exception:
        return None

    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username or parsed.password:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port not in _ALLOWED_HTTP_PORTS:
        return None

    host = (parsed.hostname or "").strip().lower()
    if not host or host.endswith(".") or host.startswith(".") or ".." in host:
        return None

    # Reject IP literals as registrable domains
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass

    # IDNA normalization (internationalized domain names)
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except Exception:
        return None

    if len(ascii_host) > 253 or "." not in ascii_host:
        return None
    labels = ascii_host.split(".")
    if len(labels) < 2:
        return None
    for lbl in labels:
        if not _VALID_LABEL_RE.match(lbl):
            return None
    if labels[-1].isdigit() or len(labels[-1]) < 2:
        return None
    return ascii_host


def strip_www_prefix(hostname: Optional[str]) -> Optional[str]:
    norm = normalize_hostname(hostname)
    if not norm:
        return None
    if norm.startswith("www.") and norm.count(".") >= 2:
        return norm[4:]
    return norm


def extract_registrable_domain(host_or_url: Optional[str]) -> Optional[str]:
    """
    Extract the registrable domain (eTLD+1) deterministically using label boundaries
    and common multi-part public suffixes. Never uses naive string suffix matching.
    """
    norm = normalize_hostname(host_or_url)
    if not norm:
        return None
    labels = norm.split(".")
    if len(labels) <= 2:
        return norm
    last_two = ".".join(labels[-2:])
    if last_two in _MULTI_PART_PUBLIC_SUFFIXES:
        if len(labels) >= 3:
            return ".".join(labels[-3:])
        return None
    return last_two


def is_same_registrable_domain(host_a: Optional[str], host_b: Optional[str]) -> bool:
    reg_a = extract_registrable_domain(host_a)
    reg_b = extract_registrable_domain(host_b)
    if not reg_a or not reg_b:
        return False
    return reg_a == reg_b


def is_authorized_crawl_host(target_host_or_url: Optional[str], authorized_domain: Optional[str]) -> bool:
    """
    Verify whether target_host_or_url belongs strictly within authorized_domain.
    Allows exact match, www. variant, and legitimate subdomains of the same
    registrable domain. Rejects deceptive suffix matches (e.g. evil-b-hive.fr
    or b-hive.fr.attacker.com) and different registrable domains (b-hive.group).
    """
    target = normalize_hostname(target_host_or_url)
    auth = strip_www_prefix(authorized_domain)
    if not target or not auth:
        return False
    if not is_same_registrable_domain(target, auth):
        return False
    return target == auth or target.endswith("." + auth)


def classify_redirect_relationship(
    source_url: str,
    target_url: str,
    authorized_domain: str,
    *,
    validate_network: bool = False,
) -> Dict[str, Any]:
    """
    Classify a redirect hop from source_url -> target_url relative to authorized_domain.
    Returns dict with:
      classification: 'SAME_DOMAIN' | 'CROSS_DOMAIN' | 'SECURITY_BLOCKED'
      source_host, target_host, source_registrable, target_registrable, reason
    """
    resolved_target = urllib.parse.urljoin(source_url, target_url)
    if validate_network:
        try:
            validate_public_url(resolved_target)
        except SSRFValidationError as exc:
            return {
                "classification": "SECURITY_BLOCKED",
                "resolved_target": resolved_target,
                "reason": str(exc),
            }

    target_host = normalize_hostname(resolved_target)
    auth_host = strip_www_prefix(authorized_domain)
    if not target_host or not auth_host:
        return {
            "classification": "SECURITY_BLOCKED",
            "resolved_target": resolved_target,
            "reason": "Malformed hostname, unsafe port, embedded credentials, or IP literal.",
        }

    src_reg = extract_registrable_domain(auth_host)
    tgt_reg = extract_registrable_domain(target_host)

    if is_authorized_crawl_host(target_host, auth_host):
        return {
            "classification": "SAME_DOMAIN",
            "resolved_target": resolved_target,
            "source_host": auth_host,
            "target_host": target_host,
            "source_registrable": src_reg,
            "target_registrable": tgt_reg,
            "reason": "Same authorized registrable domain (scheme/www/subdomain/localized path).",
        }

    return {
        "classification": "CROSS_DOMAIN",
        "resolved_target": resolved_target,
        "source_host": auth_host,
        "target_host": target_host,
        "source_registrable": src_reg,
        "target_registrable": tgt_reg,
        "reason": f"Different registrable domain ('{tgt_reg}' vs authorized '{src_reg}').",
    }


# ---------------------------------------------------------------------------
# 2. Structured Domain Migration Verification Contract
# ---------------------------------------------------------------------------

def evaluate_migration_evidence(
    source_domain: str,
    target_domain: str,
    evidence_items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Evaluate structured verification evidence for a proposed domain migration.
    Distinguishes strong evidence, weak evidence, and contradictions.
    Weak evidence alone (matching name, address, branding, or contact) is insufficient.
    Any contradiction blocks approval.
    """
    items = list(evidence_items or [])
    strong: List[Dict[str, Any]] = []
    weak: List[Dict[str, Any]] = []
    contradictions: List[Dict[str, Any]] = []

    for it in items:
        if not isinstance(it, dict):
            continue
        etype = str(it.get("type") or "").strip().upper()
        if etype in CONTRADICTION_EVIDENCE_TYPES:
            contradictions.append(it)
        elif etype in STRONG_EVIDENCE_TYPES:
            strong.append(it)
        elif etype in WEAK_EVIDENCE_TYPES:
            weak.append(it)

    # A permanent redirect alone is an observed signal, NOT proof of common ownership;
    # require either a legal/VAT/approved-record strong corroboration OR permanent redirect + corroboration.
    strong_types = {str(s.get("type") or "").upper() for s in strong}
    identity_strong_types = strong_types - {"PERMANENT_REDIRECT"}

    if contradictions:
        eligible = False
        recommendation = "REJECT_CONTRADICTION"
        summary = f"Blocked by {len(contradictions)} identity contradiction(s); cannot approve migration."
    elif identity_strong_types:
        eligible = True
        recommendation = "ELIGIBLE_FOR_OPERATOR_APPROVAL"
        summary = f"Verified strong identity corroboration present ({', '.join(sorted(strong_types))}); awaiting explicit operator approval."
    elif "PERMANENT_REDIRECT" in strong_types and weak:
        eligible = False
        recommendation = "INSUFFICIENT_STRONG_IDENTITY_EVIDENCE"
        summary = (
            "Permanent redirect + weak signals (name/address/branding/contact) alone are insufficient; "
            "add legal registration, VAT, or official website/approved-record corroboration."
        )
    elif "PERMANENT_REDIRECT" in strong_types:
        eligible = False
        recommendation = "REDIRECT_ONLY_UNVERIFIED"
        summary = "Redirect observed without independent company identity corroboration; manual verification required."
    else:
        eligible = False
        recommendation = "INSUFFICIENT_EVIDENCE"
        summary = "No strong identity verification evidence supplied."

    return {
        "source_domain": strip_www_prefix(source_domain) or source_domain,
        "target_domain": strip_www_prefix(target_domain) or target_domain,
        "strong_count": len(strong),
        "weak_count": len(weak),
        "contradiction_count": len(contradictions),
        "strong_evidence": strong,
        "weak_evidence": weak,
        "contradictions": contradictions,
        "eligible_for_approval": eligible,
        "recommendation": recommendation,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# 3. Additive Persistence: Canonical Domains, Aliases & Migration Audit
# ---------------------------------------------------------------------------

class DomainMigrationStore:
    """
    Minimal additive SQLite store for canonical domains, historical aliases,
    domain migration proposals, collision detection, and immutable audit history.
    Co-located with the primary CandidateStore SQLite database.
    """

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._get_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS candidate_domain_aliases (
                    alias_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    alias_role TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    approved_by TEXT,
                    approved_at TEXT,
                    revoked_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(candidate_id, domain)
                );

                CREATE INDEX IF NOT EXISTS idx_domain_aliases_candidate
                    ON candidate_domain_aliases (candidate_id, is_active);

                CREATE INDEX IF NOT EXISTS idx_domain_aliases_domain
                    ON candidate_domain_aliases (domain);

                CREATE TABLE IF NOT EXISTS domain_migration_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    source_domain TEXT NOT NULL,
                    target_domain TEXT NOT NULL,
                    observed_redirect_url TEXT,
                    http_status INTEGER,
                    status TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    verification_summary_json TEXT NOT NULL,
                    conflicting_candidate_id TEXT,
                    actor_id TEXT,
                    review_notes TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    decided_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_domain_proposals_candidate
                    ON domain_migration_proposals (candidate_id, status, created_at DESC);

                CREATE TABLE IF NOT EXISTS domain_migration_audit_events (
                    event_id TEXT PRIMARY KEY,
                    proposal_id TEXT,
                    candidate_id TEXT NOT NULL,
                    source_domain TEXT NOT NULL,
                    target_domain TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    details_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_domain_audit_candidate
                    ON domain_migration_audit_events (candidate_id, created_at DESC);
                """
            )
            conn.commit()

    def get_authorized_crawl_domain(
        self,
        candidate_id: str,
        registered_domain: Optional[str],
    ) -> Optional[str]:
        """Return approved ACTIVE_CANONICAL domain if present, else normalized registered_domain."""
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT domain FROM candidate_domain_aliases
                WHERE candidate_id = ? AND alias_role = 'ACTIVE_CANONICAL' AND is_active = 1
                ORDER BY approved_at DESC, created_at DESC
                LIMIT 1;
                """,
                (candidate_id,),
            ).fetchone()
        if row and row["domain"]:
            return str(row["domain"])
        return strip_www_prefix(registered_domain)

    def get_all_candidate_domains(
        self,
        candidate_id: str,
        registered_domain: Optional[str] = None,
    ) -> List[str]:
        """Return all known domains (registered, active canonical, historical aliases) for governance checks."""
        domains: List[str] = []
        reg_norm = strip_www_prefix(registered_domain)
        if reg_norm:
            domains.append(reg_norm)
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT domain FROM candidate_domain_aliases WHERE candidate_id = ? ORDER BY created_at ASC;",
                (candidate_id,),
            ).fetchall()
        for r in rows:
            d = str(r["domain"]).strip().lower()
            if d and d not in domains:
                domains.append(d)
        return domains

    def list_aliases(self, candidate_id: str) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM candidate_domain_aliases WHERE candidate_id = ? ORDER BY created_at ASC;",
                (candidate_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_proposals(self, candidate_id: str) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM domain_migration_proposals
                WHERE candidate_id = ?
                ORDER BY created_at DESC;
                """,
                (candidate_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["evidence"] = json.loads(d.get("evidence_json") or "[]")
            except Exception:
                d["evidence"] = []
            try:
                d["verification_summary"] = json.loads(d.get("verification_summary_json") or "{}")
            except Exception:
                d["verification_summary"] = {}
            out.append(d)
        return out

    def check_domain_collision(
        self,
        target_domain: str,
        candidate_id: str,
        candidate_store: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Check whether target_domain is already owned by a DIFFERENT candidate or lead.
        Never silently reassigns ownership or creates duplicate companies.
        """
        norm_target = strip_www_prefix(target_domain)
        if not norm_target:
            return None

        # 1. Check candidate_domain_aliases
        with self._get_connection() as conn:
            alias_row = conn.execute(
                """
                SELECT candidate_id, domain, alias_role FROM candidate_domain_aliases
                WHERE domain = ? AND candidate_id != ? AND is_active = 1
                LIMIT 1;
                """,
                (norm_target, candidate_id),
            ).fetchone()
            if alias_row:
                return {
                    "source": "candidate_domain_aliases",
                    "conflicting_candidate_id": alias_row["candidate_id"],
                    "domain": alias_row["domain"],
                    "detail": f"Domain '{norm_target}' is already an active alias of {alias_row['candidate_id']}.",
                }

            # 2. Check candidate_companies table directly if present in same DB
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='candidate_companies';"
            ).fetchone()
            if tbl:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(candidate_companies);").fetchall()}
                dom_col = "company_domain" if "company_domain" in cols else ("canonical_domain" if "canonical_domain" in cols else None)
                if dom_col:
                    cand_row = conn.execute(
                        f"""
                        SELECT candidate_id, company_name, {dom_col} AS dom_val FROM candidate_companies
                        WHERE LOWER({dom_col}) = ? AND candidate_id != ?
                        LIMIT 1;
                        """,
                        (norm_target, candidate_id),
                    ).fetchone()
                    if cand_row:
                        return {
                            "source": "candidate_companies",
                            "conflicting_candidate_id": cand_row["candidate_id"],
                            "company_name": cand_row["company_name"],
                            "domain": cand_row["dom_val"],
                            "detail": (
                                f"Domain '{norm_target}' is already owned by candidate "
                                f"{cand_row['candidate_id']} ({cand_row['company_name']})."
                            ),
                        }

        # 3. Check external candidate_store if provided
        if candidate_store is not None and hasattr(candidate_store, "get_by_domain"):
            existing = candidate_store.get_by_domain(norm_target)
            if existing and getattr(existing, "candidate_id", None) != candidate_id:
                return {
                    "source": "candidate_store",
                    "conflicting_candidate_id": existing.candidate_id,
                    "company_name": getattr(existing, "company_name", ""),
                    "domain": norm_target,
                    "detail": f"Domain '{norm_target}' is already owned by {existing.candidate_id}.",
                }
        return None

    def record_observed_cross_domain_redirect(
        self,
        *,
        candidate_id: str,
        source_domain: str,
        target_url: str,
        http_status: Optional[int] = None,
        extra_evidence: Optional[List[Dict[str, Any]]] = None,
        candidate_store: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Idempotently record an observed cross-domain redirect as a PROPOSED
        migration candidate. Does NOT fetch target_url and does NOT expand scope.
        """
        norm_src = strip_www_prefix(source_domain)
        norm_tgt = strip_www_prefix(target_url)
        if not norm_src or not norm_tgt or is_same_registrable_domain(norm_src, norm_tgt):
            return None

        now_iso = datetime.now(timezone.utc).isoformat()
        evidence: List[Dict[str, Any]] = []
        if http_status in (301, 308):
            evidence.append({
                "type": "PERMANENT_REDIRECT",
                "detail": f"Observed HTTP {http_status} redirect from {norm_src} to {norm_tgt}",
                "observed_url": target_url,
            })
        if extra_evidence:
            evidence.extend(extra_evidence)

        ver_summary = evaluate_migration_evidence(norm_src, norm_tgt, evidence)
        collision = self.check_domain_collision(norm_tgt, candidate_id, candidate_store=candidate_store)
        conflict_cid = collision["conflicting_candidate_id"] if collision else None
        initial_status = MigrationStatus.COLLISION_PENDING.value if conflict_cid else MigrationStatus.PROPOSED.value

        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                """
                SELECT proposal_id, status FROM domain_migration_proposals
                WHERE candidate_id = ? AND source_domain = ? AND target_domain = ?
                  AND status IN ('PROPOSED', 'COLLISION_PENDING')
                LIMIT 1;
                """,
                (candidate_id, norm_src, norm_tgt),
            ).fetchone()

            if existing:
                pid = existing["proposal_id"]
                conn.execute(
                    """
                    UPDATE domain_migration_proposals
                    SET observed_redirect_url = ?,
                        http_status = COALESCE(?, http_status),
                        status = ?,
                        evidence_json = ?,
                        verification_summary_json = ?,
                        conflicting_candidate_id = ?,
                        updated_at = ?
                    WHERE proposal_id = ?;
                    """,
                    (
                        target_url, http_status, initial_status,
                        json.dumps(evidence, ensure_ascii=False),
                        json.dumps(ver_summary, ensure_ascii=False),
                        conflict_cid, now_iso, pid,
                    ),
                )
            else:
                pid = f"dmig_{uuid.uuid4().hex[:14]}"
                conn.execute(
                    """
                    INSERT INTO domain_migration_proposals (
                        proposal_id, candidate_id, source_domain, target_domain,
                        observed_redirect_url, http_status, status,
                        evidence_json, verification_summary_json, conflicting_candidate_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        pid, candidate_id, norm_src, norm_tgt,
                        target_url, http_status, initial_status,
                        json.dumps(evidence, ensure_ascii=False),
                        json.dumps(ver_summary, ensure_ascii=False),
                        conflict_cid, now_iso, now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO domain_migration_audit_events (
                        event_id, proposal_id, candidate_id, source_domain, target_domain,
                        action, actor_id, details_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'PROPOSED', 'system_crawler', ?, ?);
                    """,
                    (
                        f"dmev_{uuid.uuid4().hex[:14]}", pid, candidate_id, norm_src, norm_tgt,
                        json.dumps({"observed_url": target_url, "http_status": http_status, "collision": conflict_cid}),
                        now_iso,
                    ),
                )
            conn.commit()

        return {
            "proposal_id": pid,
            "candidate_id": candidate_id,
            "source_domain": norm_src,
            "target_domain": norm_tgt,
            "status": initial_status,
            "conflicting_candidate_id": conflict_cid,
            "verification_summary": ver_summary,
        }

    def approve_migration(
        self,
        *,
        proposal_id: str,
        actor_id: str,
        candidate_store: Optional[Any] = None,
        review_notes: str = "",
        extra_evidence: Optional[List[Dict[str, Any]]] = None,
        validate_network_ssrf: bool = True,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Explicit authenticated operator approval of a verified domain migration.
        Enforces:
        - SSRF safety on target_domain (operator approval cannot bypass SSRF!).
        - Strong identity corroboration with zero contradictions.
        - Zero silent collision reassignment if another company owns target_domain.
        - Preserves stable candidate_id, source_domain as HISTORICAL_ALIAS, and never
          mutates operator-approved official_website, snapshots, checkpoints, or budgets.
        """
        if not actor_id or not actor_id.strip():
            return False, "Authenticated operator actor_id is required.", None

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM domain_migration_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
        if not row:
            return False, f"Domain migration proposal '{proposal_id}' not found.", None

        cid = row["candidate_id"]
        src_dom = row["source_domain"]
        tgt_dom = row["target_domain"]

        # 1. Hostname + SSRF validation (cannot be overridden by operator approval)
        norm_tgt = strip_www_prefix(tgt_dom)
        if not norm_tgt:
            return False, f"Target domain '{tgt_dom}' is malformed or disallowed.", None
        if validate_network_ssrf:
            try:
                validate_public_url(f"https://{norm_tgt}")
            except SSRFValidationError as exc:
                return False, f"SSRF security check rejected target domain '{norm_tgt}': {exc}", None

        # 2. Evidence verification
        try:
            evidence = json.loads(row["evidence_json"] or "[]")
        except Exception:
            evidence = []
        if extra_evidence:
            evidence.extend(extra_evidence)
        ver = evaluate_migration_evidence(src_dom, norm_tgt, evidence)
        if not ver["eligible_for_approval"]:
            return False, f"Migration cannot be approved: {ver['summary']}", ver

        # 3. Collision check against existing candidates/aliases
        collision = self.check_domain_collision(norm_tgt, cid, candidate_store=candidate_store)
        if collision:
            now_iso = datetime.now(timezone.utc).isoformat()
            with self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    UPDATE domain_migration_proposals
                    SET status = 'COLLISION_PENDING',
                        conflicting_candidate_id = ?,
                        updated_at = ?
                    WHERE proposal_id = ?;
                    """,
                    (collision["conflicting_candidate_id"], now_iso, proposal_id),
                )
                conn.commit()
            return False, f"Domain collision detected: {collision['detail']} Operator resolution required.", collision

        # 4. Atomic approval: preserve source as HISTORICAL_ALIAS, activate target as ACTIVE_CANONICAL
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            # Preserve source_domain as HISTORICAL_ALIAS
            conn.execute(
                """
                INSERT INTO candidate_domain_aliases (
                    alias_id, candidate_id, domain, alias_role, is_active,
                    approved_by, approved_at, created_at
                ) VALUES (?, ?, ?, 'HISTORICAL_ALIAS', 1, ?, ?, ?)
                ON CONFLICT(candidate_id, domain) DO UPDATE SET
                    alias_role = 'HISTORICAL_ALIAS',
                    is_active = 1;
                """,
                (f"dmal_{uuid.uuid4().hex[:14]}", cid, src_dom, actor_id, now_iso, now_iso),
            )
            # Demote any prior ACTIVE_CANONICAL to HISTORICAL_ALIAS
            conn.execute(
                """
                UPDATE candidate_domain_aliases
                SET alias_role = 'HISTORICAL_ALIAS'
                WHERE candidate_id = ? AND alias_role = 'ACTIVE_CANONICAL' AND domain != ?;
                """,
                (cid, norm_tgt),
            )
            # Activate target_domain as ACTIVE_CANONICAL
            conn.execute(
                """
                INSERT INTO candidate_domain_aliases (
                    alias_id, candidate_id, domain, alias_role, is_active,
                    approved_by, approved_at, created_at
                ) VALUES (?, ?, ?, 'ACTIVE_CANONICAL', 1, ?, ?, ?)
                ON CONFLICT(candidate_id, domain) DO UPDATE SET
                    alias_role = 'ACTIVE_CANONICAL',
                    is_active = 1,
                    approved_by = excluded.approved_by,
                    approved_at = excluded.approved_at,
                    revoked_at = NULL;
                """,
                (f"dmal_{uuid.uuid4().hex[:14]}", cid, norm_tgt, actor_id, now_iso, now_iso),
            )
            conn.execute(
                """
                UPDATE domain_migration_proposals
                SET status = 'APPROVED',
                    evidence_json = ?,
                    verification_summary_json = ?,
                    actor_id = ?,
                    review_notes = ?,
                    updated_at = ?,
                    decided_at = ?
                WHERE proposal_id = ?;
                """,
                (
                    json.dumps(evidence, ensure_ascii=False),
                    json.dumps(ver, ensure_ascii=False),
                    actor_id, review_notes, now_iso, now_iso, proposal_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO domain_migration_audit_events (
                    event_id, proposal_id, candidate_id, source_domain, target_domain,
                    action, actor_id, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, 'APPROVED', ?, ?, ?);
                """,
                (
                    f"dmev_{uuid.uuid4().hex[:14]}", proposal_id, cid, src_dom, norm_tgt,
                    actor_id, json.dumps({"review_notes": review_notes, "verification": ver["recommendation"]}),
                    now_iso,
                ),
            )
            conn.commit()

        return True, f"Approved verified domain migration: {src_dom} -> {norm_tgt} (candidate {cid} preserved).", {
            "proposal_id": proposal_id,
            "candidate_id": cid,
            "source_domain": src_dom,
            "target_domain": norm_tgt,
            "status": MigrationStatus.APPROVED.value,
        }

    def reject_migration(
        self,
        *,
        proposal_id: str,
        actor_id: str,
        review_notes: str = "",
    ) -> Tuple[bool, str]:
        if not actor_id or not actor_id.strip():
            return False, "Authenticated operator actor_id is required."
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT candidate_id, source_domain, target_domain FROM domain_migration_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            if not row:
                return False, f"Domain migration proposal '{proposal_id}' not found."
            conn.execute(
                """
                UPDATE domain_migration_proposals
                SET status = 'REJECTED', actor_id = ?, review_notes = ?, updated_at = ?, decided_at = ?
                WHERE proposal_id = ?;
                """,
                (actor_id, review_notes, now_iso, now_iso, proposal_id),
            )
            conn.execute(
                """
                INSERT INTO domain_migration_audit_events (
                    event_id, proposal_id, candidate_id, source_domain, target_domain,
                    action, actor_id, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, 'REJECTED', ?, ?, ?);
                """,
                (
                    f"dmev_{uuid.uuid4().hex[:14]}", proposal_id, row["candidate_id"],
                    row["source_domain"], row["target_domain"], actor_id,
                    json.dumps({"review_notes": review_notes}), now_iso,
                ),
            )
            conn.commit()
        return True, f"Rejected proposed domain migration {row['source_domain']} -> {row['target_domain']}."

    def build_operator_view(
        self,
        candidate_id: str,
        registered_domain: Optional[str],
    ) -> Dict[str, Any]:
        """Read-only summary for Research Review & Candidate Detail UI."""
        active_canonical = self.get_authorized_crawl_domain(candidate_id, registered_domain)
        aliases = self.list_aliases(candidate_id)
        proposals = self.list_proposals(candidate_id)
        pending = [p for p in proposals if p["status"] in ("PROPOSED", "COLLISION_PENDING")]
        return {
            "registered_domain": strip_www_prefix(registered_domain) or registered_domain,
            "active_canonical_domain": active_canonical,
            "aliases": aliases,
            "proposals": proposals,
            "pending_proposals": pending,
            "has_pending_migration": len(pending) > 0,
            "has_migrated": bool(
                active_canonical
                and registered_domain
                and active_canonical != strip_www_prefix(registered_domain)
            ),
        }
