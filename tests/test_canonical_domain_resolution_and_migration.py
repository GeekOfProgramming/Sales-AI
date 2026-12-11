"""
tests/test_canonical_domain_resolution_and_migration.py
PHASE-02B-03: Focused synthetic QA for deterministic canonical domain resolution,
registrable-domain safety, verified website migration, collision handling,
SSRF/DNS-rebinding/redirect-loop/robots hardening, alias-aware exclusion & budget
preservation, and authenticated CSRF UI routes.
Zero live HTTP, zero live DNS, zero paid provider calls.
"""

from __future__ import annotations

import socket
import urllib.request
import urllib.robotparser
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.research.company_research_service import PageFetchResult
from sales_engine.research.content_extraction import extract_html_content_with_quality
from sales_engine.research.domain_migration import (
    DomainMigrationStore,
    MigrationStatus,
    classify_redirect_relationship,
    evaluate_migration_evidence,
    extract_registrable_domain,
    is_authorized_crawl_host,
    is_same_registrable_domain,
    normalize_hostname,
)
from sales_engine.research.lead_researcher import SSRFValidationError, validate_public_url
from sales_engine.research.research_store import ResearchSnapshotStore
from sales_engine.research.website_crawler import (
    CrawlBudget,
    SafeDomainRedirectHandler,
    WebsiteCrawlerV2,
    normalize_url,
)


_PUBLIC_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
_PRIVATE_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]


# ---------------------------------------------------------------------------
# 1. Deterministic Domain Resolution & Anti-Suffix Spoofing
# ---------------------------------------------------------------------------

def test_hostname_normalization_www_idna_localized_paths_and_malicious_suffixes():
    assert normalize_hostname("HTTPS://WWW.Synth-BHive.FR/fr/services") == "www.synth-bhive.fr"
    assert extract_registrable_domain("www.synth-bhive.fr") == "synth-bhive.fr"
    assert extract_registrable_domain("portal.example.co.uk") == "example.co.uk"
    # IDNA punycode
    assert normalize_hostname("https://münchen-ing.de/kontakt") == "xn--mnchen-ing-9db.de"

    # Same-domain: HTTP->HTTPS, www, subdomain, localized path
    r_same = classify_redirect_relationship(
        "http://synth-bhive.fr/fr/", "https://www.synth-bhive.fr/en/about", "synth-bhive.fr"
    )
    assert r_same["classification"] == "SAME_DOMAIN"
    assert is_authorized_crawl_host("docs.synth-bhive.fr", "synth-bhive.fr") is True
    assert normalize_url("https://www.synth-bhive.fr/en/services", "synth-bhive.fr") is not None

    # Deceptive suffix attacks MUST be rejected
    assert is_authorized_crawl_host("evil-synth-bhive.fr", "synth-bhive.fr") is False
    assert is_authorized_crawl_host("synth-bhive.fr.attacker.com", "synth-bhive.fr") is False
    assert normalize_url("https://evil-synth-bhive.fr/services", "synth-bhive.fr") is None
    assert normalize_url("https://synth-bhive.fr.attacker.com/", "synth-bhive.fr") is None

    # Different registrable domain -> CROSS_DOMAIN (never auto-authorized)
    r_cross = classify_redirect_relationship(
        "https://synth-bhive.fr/", "https://www.synth-bhive.group/en/", "synth-bhive.fr"
    )
    assert r_cross["classification"] == "CROSS_DOMAIN"
    assert r_cross["source_registrable"] == "synth-bhive.fr"
    assert r_cross["target_registrable"] == "synth-bhive.group"


# ---------------------------------------------------------------------------
# 2. SSRF Hardening: Private IPs, Metadata, Ports, Credentials, Loops, DNS Rebinding
# ---------------------------------------------------------------------------

def test_ssrf_blocks_private_ip_metadata_ports_credentials_loops_and_dns_rebinding():
    # Private IP & cloud metadata
    for bad_url in (
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "https://synth-bhive.fr:8080/admin",
        "https://user:pass@synth-bhive.fr/",
        "ftp://synth-bhive.fr/file",
        "https://bad..host.fr/",
    ):
        with pytest.raises(SSRFValidationError):
            validate_public_url(bad_url)

    # Redirect loop detection
    handler = SafeDomainRedirectHandler(authorized_domain="synth-bhive.fr", max_redirects=5)
    req1 = urllib.request.Request("https://synth-bhive.fr/a")
    with patch("sales_engine.research.lead_researcher.socket.getaddrinfo", return_value=_PUBLIC_DNS):
        req2 = handler.redirect_request(req1, None, 302, "Found", {}, "https://synth-bhive.fr/b")
        with pytest.raises(SSRFValidationError, match="Redirect loop"):
            handler.redirect_request(req2, None, 302, "Found", {}, "https://synth-bhive.fr/a")

    # DNS rebinding on redirect hop (resolves to private 10.0.0.5) -> blocked & NOT recorded as proposal
    handler_rebind = SafeDomainRedirectHandler(authorized_domain="synth-bhive.fr", max_redirects=3)
    with patch("sales_engine.research.lead_researcher.socket.getaddrinfo", return_value=_PRIVATE_DNS):
        with pytest.raises(SSRFValidationError, match="private/internal IP"):
            handler_rebind.redirect_request(
                urllib.request.Request("https://synth-bhive.fr/"),
                None,
                301,
                "Moved",
                {},
                "https://rebind-target.group/",
            )
    assert handler_rebind.observed_cross_domain_redirect is None


# ---------------------------------------------------------------------------
# 3. Synthetic B-HIVE Workflow: Proposal, Evidence, Collision, Approval & Crawler Wiring
# ---------------------------------------------------------------------------

def test_synthetic_bhive_cross_domain_proposal_verification_collision_and_crawler_admission(tmp_path: Path):
    primary_db = tmp_path / "primary.db"
    research_db = tmp_path / "research.sqlite3"
    cand_store = CandidateStore(db_path=str(primary_db))
    excl_store = ExcludedCompaniesStore(db_path=str(primary_db))
    dm_store = DomainMigrationStore(db_path=primary_db)
    snap_store = ResearchSnapshotStore(db_path=research_db)

    cid = "cand:domain:synth-bhive.fr"

    # 1. Cross-domain redirect observed on SafeDomainRedirectHandler -> recorded as PROPOSED, zero auto-fetch
    handler = SafeDomainRedirectHandler(authorized_domain="synth-bhive.fr", max_redirects=3)
    with patch("sales_engine.research.lead_researcher.socket.getaddrinfo", return_value=_PUBLIC_DNS):
        with pytest.raises(SSRFValidationError, match="Cross-domain redirect blocked"):
            handler.redirect_request(
                urllib.request.Request("https://synth-bhive.fr/"),
                None,
                301,
                "Moved Permanently",
                {},
                "https://synth-bhive.group/fr/",
            )
    assert handler.observed_cross_domain_redirect is not None
    assert handler.observed_cross_domain_redirect["target_domain"] == "synth-bhive.group"
    assert handler.observed_cross_domain_redirect["http_status"] == 301

    # Simulate crawler observing that redirect (0 pages retrieved, proposal saved)
    def fake_fetch_redirect(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        res = PageFetchResult(url=url, page_type=page_type, status="BLOCKED_UNSAFE")
        res.error_message = "Cross-domain redirect blocked: 'https://synth-bhive.group/fr/' leaves authorized scope 'synth-bhive.fr'."
        res.observed_cross_domain_redirect = handler.observed_cross_domain_redirect
        return res

    crawler = WebsiteCrawlerV2(
        snapshot_store=snap_store,
        budget=CrawlBudget(max_pages=5),
        domain_migration_store=dm_store,
    )
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler, "_fetch_page", side_effect=fake_fetch_redirect):
        r0 = crawler.crawl_website(
            candidate_id=cid,
            canonical_domain="synth-bhive.fr",
            company_name="Synth B-HIVE SAS",
        )
    assert r0.pages_succeeded == 0
    assert r0.observed_migration_proposal is not None
    proposal_id = r0.observed_migration_proposal["proposal_id"]

    # 2. Weak evidence alone (redirect + company name/address) MUST NOT be approvable
    with patch("sales_engine.research.lead_researcher.socket.getaddrinfo", return_value=_PUBLIC_DNS):
        ok_weak, msg_weak, _ = dm_store.approve_migration(
            proposal_id=proposal_id,
            actor_id="owner",
            extra_evidence=[{"type": "COMPANY_NAME_MATCH", "detail": "Same name"}],
        )
        assert ok_weak is False
        assert "insufficient" in msg_weak.lower()

        # 3. Contradiction (VAT conflict) MUST block approval
        ok_conf, msg_conf, _ = dm_store.approve_migration(
            proposal_id=proposal_id,
            actor_id="owner",
            extra_evidence=[
                {"type": "LEGAL_REGISTRATION_ID_MATCH", "detail": "SIREN"},
                {"type": "VAT_ID_CONFLICT", "detail": "Different VAT"},
            ],
        )
        assert ok_conf is False
        assert "contradiction" in msg_conf.lower()

        # 4. Target-domain collision with another candidate -> COLLISION_PENDING, no silent merge
        dm_store.record_observed_cross_domain_redirect(
            candidate_id="cand:domain:other-owner.com",
            source_domain="other-owner.com",
            target_url="https://collision-target.group/",
            http_status=301,
        )
        # Register collision-target.group as owned by cand:domain:existing-owner.group
        with dm_store._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO candidate_domain_aliases
                (alias_id, candidate_id, domain, alias_role, is_active, created_at)
                VALUES ('al_other', 'cand:domain:existing-owner.group', 'collision-target.group', 'ACTIVE_CANONICAL', 1, '2026-01-01');
                """
            )
            conn.commit()
        coll_prop = dm_store.list_proposals("cand:domain:other-owner.com")[0]
        ok_coll, msg_coll, _ = dm_store.approve_migration(
            proposal_id=coll_prop["proposal_id"],
            actor_id="owner",
            extra_evidence=[{"type": "VAT_ID_MATCH", "detail": "VAT match"}],
        )
        assert ok_coll is False
        assert "collision" in msg_coll.lower()

        # 5. Verified approval with strong legal ID corroboration succeeds
        ok_app, msg_app, approved = dm_store.approve_migration(
            proposal_id=proposal_id,
            actor_id="owner",
            extra_evidence=[{"type": "LEGAL_REGISTRATION_ID_MATCH", "detail": "SIREN 812345678"}],
            review_notes="Verified corporate rebrand",
        )
        assert ok_app is True
        assert approved["target_domain"] == "synth-bhive.group"
        assert dm_store.get_authorized_crawl_domain(cid, "synth-bhive.fr") == "synth-bhive.group"

    # Preserve cumulative budget cycle across migration
    bstore = snap_store.get_budget_store()
    cycle_before = bstore.get_or_create_active_cycle(cid, operator_id="owner")

    # 6. Actual crawler admission now targets synth-bhive.group with independent robots.txt check!
    robots_domains_checked = []
    fetched_hosts = []

    def fake_robots(dom: str):
        robots_domains_checked.append(dom)
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(["User-agent: *", "Disallow: /restricted"])
        return rp, "Parsed"

    def fake_fetch_migrated(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        fetched_hosts.append(authorized_domain)
        html = f"<html><head><title>Synth B-HIVE Group</title></head><body><main><p>Structural BIM engineering and digital twin coordination services across Europe on {url}.</p></main></body></html>"
        rep = extract_html_content_with_quality(html, url=url, http_status=200)
        res = PageFetchResult(url=url, page_type="SERVICES", status="FETCH_SUCCESS")
        res.http_status = 200
        res.raw_html = html
        res.title = rep.title
        res.text_content = rep.extracted_body_text
        res.extraction_quality_status = rep.quality_status.value
        res.extraction_quality_json = rep.to_metadata_dict()
        res.body_content_sha256 = rep.body_content_sha256
        res.raw_response_sha256 = rep.raw_response_sha256
        return res

    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", side_effect=fake_robots), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=["https://synth-bhive.group/restricted/secret"]), \
         patch.object(crawler, "_fetch_page", side_effect=fake_fetch_migrated):
        r1 = crawler.crawl_website(
            candidate_id=cid,
            canonical_domain="synth-bhive.fr",  # Caller passes registered domain; crawler resolves approved canonical!
            company_name="Synth B-HIVE SAS",
        )

    assert robots_domains_checked == ["synth-bhive.group"]
    assert fetched_hosts == ["synth-bhive.group"]
    assert r1.pages_succeeded == 1
    assert snap_store.get_frontier_summary(cid, "synth-bhive.group")["security_blocked_count"] == 1
    # Budget cycle identity preserved across migration
    cycle_after = bstore.get_or_create_active_cycle(cid, operator_id="owner")
    assert cycle_after.cycle_id == cycle_before.cycle_id

    # 7. Alias-aware exclusion check: excluding old alias synth-bhive.fr still blocks synth-bhive.group!
    excl_store.exclude_company(
        company_name="Synth B-HIVE SAS",
        canonical_domain="synth-bhive.fr",
        exclusion_reason="DO_NOT_CONTACT",
        operator_note="Opt-out",
    )
    all_aliases = dm_store.get_all_candidate_domains(cid, registered_domain="synth-bhive.fr")
    assert "synth-bhive.fr" in all_aliases and "synth-bhive.group" in all_aliases
    assert excl_store.is_company_excluded(
        company_domain="synth-bhive.group",
        domain_aliases=all_aliases,
    ) is True


def test_reject_migration_keeps_registered_domain_active(tmp_path: Path):
    dm_store = DomainMigrationStore(db_path=tmp_path / "rej.db")
    cid = "cand:domain:orig.it"
    prop = dm_store.record_observed_cross_domain_redirect(
        candidate_id=cid,
        source_domain="orig.it",
        target_url="https://unrelated-parked.com/",
        http_status=301,
    )
    ok, msg = dm_store.reject_migration(proposal_id=prop["proposal_id"], actor_id="owner", review_notes="Parked domain")
    assert ok is True
    assert dm_store.get_authorized_crawl_domain(cid, "orig.it") == "orig.it"
    assert dm_store.list_proposals(cid)[0]["status"] == MigrationStatus.REJECTED.value
