"""
tests/test_pybim_knowledge_sync.py
Focused offline QA for PHASE-02K-03 (GitHub & Website Knowledge Synchronization):
- Immutable commit resolution & no silent branch fallback
- Source provenance recording, identical source deduplication, cache reuse, explicit refresh
- Repository unavailable, website unavailable, partial retrieval -> last-known-good fallback
- EN/IT/DE identity preservation, translation discrepancy, repo/live divergence, ambiguous rename
- New service detection, material change, non-material editorial change, confirmed removal
- Commercial approval preservation (62/6/3, 34/18/10), no auto-promotion, frozen historical refs
- Unsafe URL/redirect rejection & zero JS execution
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from sales_engine.knowledge import (
    DEFAULT_PYBIM_REF,
    DEFAULT_PYBIM_REPO,
    GitHubKnowledgeConnector,
    GitHubSourceConfig,
    PybimKnowledgeStore,
    PybimKnowledgeSyncService,
    PybimWebsiteVerifier,
    get_email_generation_context,
    import_pybim_knowledge,
    reconcile_knowledge_sources,
    parse_js_data_safely,
)

def _resolve_knowledge_input_dir() -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    for candidate in (
        repo_root.parent / "Knowledge-Input",
        Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input"),
    ):
        if candidate.is_dir():
            return candidate
    return repo_root.parent / "Knowledge-Input"


_KI_DIR = _resolve_knowledge_input_dir()
CATALOG_PATH = _KI_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_PATH = _KI_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _build_full_services_js(snapshot, *, mutate_fn=None, extra_items=None, drop_ids=None) -> str:
    drop_ids = set(drop_ids or [])
    items = []
    for s in snapshot.services:
        if s.service_id in drop_ids:
            continue
        entry = {
            "service_id": s.service_id,
            "family_number": s.family_number,
            "names": dict(s.names),
            "description_fa": s.description_fa,
            "deliverable_example_fa": s.deliverable_example_fa,
            "audiences": list(s.audiences),
        }
        if mutate_fn:
            mutate_fn(entry)
        items.append(entry)
    for ex in (extra_items or []):
        items.append(ex)
    return "export const servicesPageData = " + json.dumps({"services": items}, ensure_ascii=False) + ";\n"


def _make_gh_transport(commit_sha: str, file_map: dict[str, str], *, requested_ref: str = DEFAULT_PYBIM_REF, missing_ref: bool = False, fail_paths: set[str] | None = None, calls_counter: dict | None = None):
    fail_paths = fail_paths or set()

    def handler(req: httpx.Request) -> httpx.Response:
        if calls_counter is not None:
            calls_counter["n"] += 1
        url = str(req.url)
        if f"/commits/" in url:
            if missing_ref or requested_ref.replace("/", "%2F") not in url:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"sha": commit_sha})
        if "/contents/" in url:
            # Verify every file request is pinned to exact immutable commit_sha!
            assert f"ref={commit_sha}" in url
            for path, content in file_map.items():
                if f"/contents/{path}" in url:
                    if path in fail_paths:
                        return httpx.Response(503, json={"message": "Upstream error"})
                    etag = f'W/"{commit_sha[:8]}-{len(content)}"'
                    if req.headers.get("If-None-Match") == etag:
                        return httpx.Response(304)
                    return httpx.Response(
                        200,
                        headers={"ETag": etag},
                        json={"sha": f"blob_{path[-6:]}", "encoding": "base64", "content": _b64(content)},
                    )
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _make_web_transport(snapshot, *, omit_en_name: str | None = None, fail_all: bool = False, redirect_to: str | None = None, calls_counter: dict | None = None):
    def handler(req: httpx.Request) -> httpx.Response:
        if calls_counter is not None:
            calls_counter["n"] += 1
        if redirect_to:
            return httpx.Response(302, headers={"Location": redirect_to})
        if fail_all:
            return httpx.Response(503, text="Unavailable")
        url = str(req.url)
        lang = "it" if "/it/" in url else ("de" if "/de/" in url else "en")
        headings = []
        for s in snapshot.services:
            nm = s.names.get(lang) or s.names.get("en") or ""
            if lang == "en" and omit_en_name and nm == omit_en_name:
                continue
            headings.append(f"<h3>{nm}</h3>")
        html = "<html><body><h1>pyBIM Services</h1>" + "".join(headings) + "</body></html>"
        etag = f'W/"web-{lang}-{len(html)}"'
        if req.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": etag}, text=html)

    return httpx.MockTransport(handler)


def _base_files(services_js: str) -> dict[str, str]:
    return {
        "lib/translations/en/about.json": json.dumps({"title": "About pyBIM"}),
        "lib/translations/it/about.json": json.dumps({"title": "Chi siamo pyBIM"}),
        "lib/translations/de/about.json": json.dumps({"title": "Über pyBIM"}),
        "lib/data/servicesPageData.js": services_js,
        "lib/data/home.json": json.dumps({"brand": "pyBIM"}),
        "lib/translations/en/contact.json": json.dumps({"city": "Padua, Italy"}),
        "lib/seo.js": "export const seoRoutes = { en: '/en/services', it: '/it/services', de: '/de/services' };",
    }


def _seed_store(tmp_path):
    store = PybimKnowledgeStore(tmp_path / "kb_sync.sqlite3")
    active = import_pybim_knowledge(
        CATALOG_PATH,
        EMAIL_MASTER_PATH,
        store=store,
        actor="owner",
        activate_initial=True,
    )
    assert len(active.services) == 62
    assert len(active.families) == 6
    assert len(active.cross_cutting_packages) == 3
    return store, active


def test_01_immutable_commit_provenance_cache_reuse_and_explicit_refresh(tmp_path):
    """Immutable commit resolution, provenance persistence, TTL cache reuse, and explicit refresh."""
    store, active = _seed_store(tmp_path)
    files = _base_files(_build_full_services_js(active))
    gh_calls = {"n": 0}
    web_calls = {"n": 0}

    gh_conn = GitHubKnowledgeConnector(
        GitHubSourceConfig(repo=DEFAULT_PYBIM_REPO, requested_ref=DEFAULT_PYBIM_REF),
        transport=_make_gh_transport(COMMIT_A, files, calls_counter=gh_calls),
        token_resolver=lambda: None,
    )
    web_ver = PybimWebsiteVerifier(transport=_make_web_transport(active, calls_counter=web_calls))
    svc = PybimKnowledgeSyncService(store, github_connector=gh_conn, website_verifier=web_ver, cache_ttl_seconds=3600)

    # First sync -> fetches commit + 7 files + 3 live pages -> unchanged
    run1 = svc.synchronize(explicit_refresh=False, actor="owner")
    assert run1.status == "synced_unchanged"
    assert run1.resolved_commit_sha == COMMIT_A
    assert run1.github_status == "complete"
    assert run1.website_status == "complete"
    assert gh_calls["n"] == 8  # 1 commit + 7 files
    assert web_calls["n"] == 3

    # Batch freshness contract -> fresh, frozen_ref bound to active version
    fresh = svc.check_batch_freshness()
    assert fresh.freshness_state == "fresh"
    assert fresh.refresh_recommended is False
    assert fresh.frozen_ref.snapshot_id == active.snapshot_id

    # Second sync within TTL without explicit_refresh -> reuses cache (0 network calls!)
    run2 = svc.synchronize(explicit_refresh=False, actor="owner")
    assert run2.status == "reused_cache"
    assert run2.reused_cache is True
    assert gh_calls["n"] == 8
    assert web_calls["n"] == 3

    # Explicit refresh on same commit SHA -> 1 commit check, 0 file redownloads, 3 conditional 304 web checks!
    run3 = svc.synchronize(explicit_refresh=True, actor="owner")
    assert run3.status == "synced_unchanged"
    assert gh_calls["n"] == 9  # Only commit SHA resolution; all 7 files reused from cache!
    assert web_calls["n"] == 6  # Conditional 304 Not Modified


def test_02_missing_ref_unavailable_partial_and_last_known_good_fallback(tmp_path):
    """Missing ref never substitutes main; unavailable/partial sources preserve active baseline without destructive writes."""
    store, active = _seed_store(tmp_path)
    files = _base_files(_build_full_services_js(active))

    # 1. Missing ref -> ref_not_found, fallback_last_known_good, active untouched
    gh_missing = GitHubKnowledgeConnector(
        GitHubSourceConfig(repo=DEFAULT_PYBIM_REPO, requested_ref="nonexistent/branch"),
        transport=_make_gh_transport(COMMIT_A, files, requested_ref="nonexistent/branch", missing_ref=True),
        token_resolver=lambda: None,
    )
    web_down = PybimWebsiteVerifier(transport=_make_web_transport(active, fail_all=True))
    svc1 = PybimKnowledgeSyncService(store, github_connector=gh_missing, website_verifier=web_down)
    r_miss = svc1.synchronize(explicit_refresh=True)
    assert r_miss.status == "fallback_last_known_good"
    assert r_miss.github_status == "ref_not_found"
    assert r_miss.website_status == "unavailable"
    assert r_miss.staged_snapshot_id is None
    assert store.get_active_snapshot().snapshot_id == active.snapshot_id

    # 2. Partial GitHub retrieval -> incomplete_or_unverified_source, NO destructive withdrawals or staged snapshot
    gh_partial = GitHubKnowledgeConnector(
        GitHubSourceConfig(repo=DEFAULT_PYBIM_REPO, requested_ref=DEFAULT_PYBIM_REF),
        transport=_make_gh_transport(COMMIT_A, files, fail_paths={"lib/data/servicesPageData.js"}),
        token_resolver=lambda: None,
    )
    svc2 = PybimKnowledgeSyncService(store, github_connector=gh_partial, website_verifier=web_down)
    r_part = svc2.synchronize(explicit_refresh=True)
    assert r_part.status == "fallback_last_known_good"
    assert r_part.github_status == "partial"
    assert r_part.reconciliation.overall_classification == "incomplete_or_unverified_source"
    assert r_part.staged_snapshot_id is None
    assert len(store.list_snapshots()) == 1  # Active baseline untouched


def test_03_new_material_editorial_removal_divergence_and_approval_safety(tmp_path):
    """New service, material change, confirmed removal, translation discrepancy, repo/live divergence, and commercial approval safety."""
    store, active = _seed_store(tmp_path)
    first_sid = active.services[0].service_id
    second_sid = active.services[1].service_id
    third_sid = active.services[2].service_id
    removed_sid = active.services[-1].service_id

    def _mutate(entry):
        if entry["service_id"] == first_sid:
            entry["description_fa"] = "Updated material technical scope and deliverables"
        elif entry["service_id"] == second_sid:
            entry["names"]["en"] = entry["names"]["en"] + " (EN Editorial Rename)"
        elif entry["service_id"] == third_sid:
            entry["editorial_note"] = "Minor punctuation copy edit"

    new_svc = {
        "service_id": "S7-01",
        "family_number": 6,
        "names": {"en": "New AI BIM Audit", "it": "Nuovo Audit BIM AI", "de": "Neues KI-BIM-Audit"},
        "description_fa": "New proposed service from GitHub",
        "audiences": ["general_contractors"],
    }
    unmatched_rename = {"names": {"en": active.services[3].names["en"] + " Renamed"}}
    js_text = _build_full_services_js(
        active,
        mutate_fn=_mutate,
        extra_items=[new_svc, unmatched_rename],
        drop_ids={removed_sid},
    )
    files = _base_files(js_text)

    gh_conn = GitHubKnowledgeConnector(
        GitHubSourceConfig(repo=DEFAULT_PYBIM_REPO, requested_ref=DEFAULT_PYBIM_REF),
        transport=_make_gh_transport(COMMIT_B, files),
        token_resolver=lambda: None,
    )
    web_ver = PybimWebsiteVerifier(
        transport=_make_web_transport(active, omit_en_name=active.services[4].names["en"])
    )
    svc = PybimKnowledgeSyncService(store, github_connector=gh_conn, website_verifier=web_ver)
    res = svc.synchronize(explicit_refresh=True, actor="owner")

    assert res.status == "staged_for_review"
    assert res.staged_snapshot_id is not None
    # Active snapshot MUST NOT be auto-activated on material change!
    assert store.get_active_snapshot().snapshot_id == active.snapshot_id

    rec = res.reconciliation
    assert rec.material_changes_detected is True
    assert rec.requires_human_review is True
    assert len(rec.ambiguous_renames) == 1
    by_sid = {e.service_id: e for e in rec.service_entries}
    assert by_sid[first_sid].classification == "material_service_change"
    assert by_sid[second_sid].classification == "translation_discrepancy"
    assert by_sid[third_sid].classification == "non_material_editorial_change"
    assert by_sid[removed_sid].classification == "confirmed_removed_service"
    assert by_sid["S7-01"].classification == "added_service"
    assert by_sid["S7-01"].commercial_status == "needs_human_review"

    # Staged snapshot preserves non-service inventories & never auto-promotes S7-01 or material change
    staged = store.get_snapshot(res.staged_snapshot_id)
    assert staged.lifecycle_state == "proposed"
    assert staged.parent_snapshot_id == active.snapshot_id
    staged_map = {s.service_id: s for s in staged.services}
    assert staged_map["S7-01"].commercial_status == "needs_human_review"
    assert staged_map[first_sid].commercial_status == "needs_human_review"
    assert removed_sid not in staged_map

    # Recording approval revision preserves unchanged approvals, flags new/material for review, marks removed 'withdrawn'
    rev2 = store.record_approval_revision(
        staged.snapshot_id,
        actor="owner",
        reason="Review sync changes",
        base_revision=active.approval_revision,
    )
    assert rev2.service_approvals["S7-01"].approved_status == "needs_human_review"
    assert rev2.service_approvals[first_sid].approved_status == "needs_human_review"
    assert rev2.service_approvals[removed_sid].approval_decision == "withdrawn"

    # Email generation context excludes withdrawn & needs_human_review services
    email_ctx = get_email_generation_context(staged, market="DE", approval_revision_record=rev2)
    elig_ids = {s["service_id"] for s in email_ctx["eligible_services"]}
    assert removed_sid not in elig_ids
    assert "S7-01" not in elig_ids
    assert first_sid not in elig_ids
    assert email_ctx["outbound_language"] == "en"


def test_04_unsafe_urls_redirects_and_no_js_execution(tmp_path):
    """Rejects unsafe URLs/redirects and refuses executable JS constructs without executing them."""
    # 1. Unsafe JS constructs rejected statically
    with pytest.raises(ValueError, match="prohibited"):
        parse_js_data_safely("export const x = eval('1+1');")
    with pytest.raises(ValueError, match="prohibited"):
        parse_js_data_safely("const fs = require('fs'); export const a = { k: 1 };")
    with pytest.raises(ValueError, match="prohibited"):
        parse_js_data_safely("export const x = { a: `${process.env.SECRET}` };")

    # 2. Unsafe URLs & external redirects blocked in website verifier
    verifier_bad_url = PybimWebsiteVerifier(
        urls={"en": "http://127.0.0.1/en/services", "it": "https://evil.example.com/it/services"}
    )
    rep_bad = verifier_bad_url.verify_all()
    assert rep_bad.overall_status == "unavailable"
    assert rep_bad.pages["en"].retrieval_status == "unsafe_url"
    assert rep_bad.pages["it"].retrieval_status == "unsafe_url"

    verifier_redir = PybimWebsiteVerifier(
        urls={"en": "https://www.pybim.com/en/services"},
        transport=_make_web_transport(
            _seed_store(tmp_path)[1],
            redirect_to="https://attacker.example.com/phish",
        ),
    )
    rep_redir = verifier_redir.verify_all()
    assert rep_redir.pages["en"].retrieval_status == "unsafe_redirect"


def test_05_seo_js_static_constants_and_helper_functions():
    """Safely extracts static SEO exports even when benign ESM helper functions follow."""
    seo_src = """
    export const SUPPORTED_LOCALES = ['en', 'it', 'de'];
    export const DEFAULT_LOCALE = 'en';
    export const DOMAIN_COM = 'https://www.pybim.com';
    export const DOMAIN_IT = 'https://www.pybim.it';
    export const CANONICAL_DOMAINS = {
      en: DOMAIN_COM,
      it: DOMAIN_IT,
      de: DOMAIN_COM,
    };
    export const CORE_INDEXABLE_ROUTES = ['', '/services', '/about'];

    export function getCanonicalUrl(locale, path = '') {
      const domain = CANONICAL_DOMAINS[locale] || DOMAIN_COM;
      return `${domain}/${locale}${path}`;
    }
    """
    parsed = parse_js_data_safely(seo_src)
    assert parsed["SUPPORTED_LOCALES"] == ["en", "it", "de"]
    assert parsed["DEFAULT_LOCALE"] == "en"
    assert parsed["DOMAIN_COM"] == "https://www.pybim.com"
    assert parsed["DOMAIN_IT"] == "https://www.pybim.it"
    assert parsed["CANONICAL_DOMAINS"] == {
        "en": "https://www.pybim.com",
        "it": "https://www.pybim.it",
        "de": "https://www.pybim.com",
    }
    assert parsed["CORE_INDEXABLE_ROUTES"] == ["", "/services", "/about"]


def test_06_services_page_data_static_refs_and_unsafe_rejection():
    """Parses servicesPageData static structure with dotted $ref markers while rejecting dynamic JS."""
    spd_src = """
    import { executionArchitecture } from './services/executionArchitecture';
    import { integrationPathways } from './services/integrationPathways';

    export const servicesPageData = {
      en: {
        coreCapabilities: {
          cards: [
            { id: 'validation', title: 'Model Quality & Information Verification' },
            { id: 'automation', title: 'Revit Automation & Parameter Management' },
            { id: 'workflows', title: 'Multidisciplinary BIM Coordination' },
          ],
        },
        executionArchitecture: executionArchitecture.en,
        integrationPathways: integrationPathways.en,
      },
      it: {
        coreCapabilities: { cards: [] },
        executionArchitecture: executionArchitecture.it,
      },
    };
    """
    parsed = parse_js_data_safely(spd_src)
    spd = parsed["servicesPageData"]
    assert len(spd["en"]["coreCapabilities"]["cards"]) == 3
    assert spd["en"]["executionArchitecture"] == {"$ref": "executionArchitecture.en"}
    assert spd["en"]["integrationPathways"] == {"$ref": "integrationPathways.en"}
    assert spd["it"]["executionArchitecture"] == {"$ref": "executionArchitecture.it"}

    # Dynamic/executable constructs remain strictly rejected
    with pytest.raises(ValueError, match="prohibited"):
        parse_js_data_safely("export const x = new Function('return 1')();")
    with pytest.raises(ValueError, match="prohibited"):
        parse_js_data_safely("export const x = import('./evil.js');")
    with pytest.raises(ValueError, match="template interpolation"):
        parse_js_data_safely("export const x = { url: `${domain}/services` };")


def test_07_editorial_website_summary_preserves_62_catalog_services(tmp_path):
    """Editorial servicesPageData.js (3 cards, 3 roadmap phases) never deletes the 62 catalog services."""
    store, active = _seed_store(tmp_path)
    assert len(active.services) == 62

    editorial_spd = """
    export const servicesPageData = {
      en: {
        coreCapabilities: {
          cards: [
            { id: 'validation', title: 'Model Quality & Information Verification' },
            { id: 'automation', title: 'Revit Automation & Parameter Management' },
            { id: 'workflows', title: 'Multidisciplinary BIM Coordination' },
          ],
        },
        roadmap: {
          cards: [
            { phase: 'PHASE I', title: 'BIM Engineering Services' },
            { phase: 'PHASE II', title: 'pyBIM Cloud Connect' },
            { phase: 'PHASE III', title: 'Sovereign Enterprise Edge AI' },
          ],
        },
      },
    };
    """
    seo_js = """
    export const DOMAIN_COM = 'https://www.pybim.com';
    export const DOMAIN_IT = 'https://www.pybim.it';
    export const CANONICAL_DOMAINS = { en: DOMAIN_COM, it: DOMAIN_IT, de: DOMAIN_COM };
    export function getCanonicalUrl(locale) { return `${DOMAIN_COM}/${locale}`; }
    """
    files = {
        "lib/translations/en/about.json": json.dumps({"title": "About"}),
        "lib/translations/it/about.json": json.dumps({"title": "Chi siamo"}),
        "lib/translations/de/about.json": json.dumps({"title": "Über uns"}),
        "lib/data/servicesPageData.js": editorial_spd,
        "lib/data/home.json": json.dumps({"en": {}, "it": {}, "de": {}}),
        "lib/translations/en/contact.json": json.dumps({"title": "Contact"}),
        "lib/seo.js": seo_js,
    }
    gh = GitHubKnowledgeConnector(
        GitHubSourceConfig(),
        transport=_make_gh_transport("3a5dc133a86a76be5ceee61b002f67f87f57d645", files),
    )
    bundle = gh.fetch_sources()
    assert bundle.status == "complete"
    assert bundle.artifacts["lib/data/servicesPageData.js"].retrieval_status == "ok"
    assert bundle.artifacts["lib/seo.js"].retrieval_status == "ok"

    report = reconcile_knowledge_sources(active, github_result=bundle, website_report=None)
    assert report.github_status == "complete"
    assert report.summary_counts.get("confirmed_removed_service", 0) == 0
    assert report.summary_counts.get("unchanged", 0) == 62
    assert report.safe_to_stage_snapshot is False
