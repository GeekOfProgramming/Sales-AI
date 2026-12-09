import pytest
from backend.schemas import ContactCandidate
from backend.sales_ui.router import (
    derive_company_outreach_status,
    derive_mailbox_draft_outreach_state,
    evaluate_candidate_readiness,
)
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxDraftRecord
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.research_store import ResearchSnapshotStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def hotfix_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "hotfix_leads_drafts.sqlite3")
    research_db = str(tmp_path / "hotfix_research.sqlite3")

    monkeypatch.setenv("SALES_OUTREACH_DB", db_path)
    monkeypatch.setenv("SALESAI_DB_PATH", db_path)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_path)
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", research_db)
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")

    cand_store = CandidateStore(db_path=db_path)
    reg_store = LeadRegisterStore(db_path=db_path)
    rev_store = ReviewStore(db_path=db_path)
    supp_store = SuppressionStore(review_store=rev_store)
    res_store = ResearchSnapshotStore(research_db)
    mb_repo = MailboxRepository(db_path=db_path)
    mb_repo.apply_migrations()
    from sales_engine.inbox.models import MailboxAccountRecord
    mb_repo.save_account(
        MailboxAccountRecord(
            account_id="acc_info_com",
            email_address="info@pybim.com",
            display_name="pyBIM Info COM",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="smtps.register.it",
            smtp_port=465,
            username="info@pybim.com",
            credential_ref="env:TEST_CRED",
        )
    )

    return {
        "db_path": db_path,
        "research_db": research_db,
        "cand_store": cand_store,
        "reg_store": reg_store,
        "rev_store": rev_store,
        "supp_store": supp_store,
        "res_store": res_store,
        "mb_repo": mb_repo,
    }


def _seed_ready_company(env, cid: str, name: str, domain: str, email: str, *, suppressed: bool = False, pec_only: bool = False):
    cand_store: CandidateStore = env["cand_store"]
    reg_store: LeadRegisterStore = env["reg_store"]
    cand = CandidateCompany(
        candidate_id=cid,
        company_name=name,
        company_domain=domain,
        country="Italy",
        city="Milan",
        company_tier=CompanyTier.tier_1,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        manual_review_decision="APPROVED",
        research_status="completed",
        suppressed=suppressed,
        cold_outreach_allowed=not suppressed,
    )
    cand_store.save_candidate(cand)
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=abs(hash(cid)) % 100000 + 1,
            company_name=name,
            official_website=f"https://{domain}",
            business_activities="BIM Engineering",
            verification_status="OPERATOR_REVIEWED",
            priority_level="A",
        )
    )
    cand_store.save_contact(
        ContactCandidate(
            contact_id=f"cnt_{cid}",
            first_name="Marco",
            last_name="Rossi",
            full_name="Marco Rossi",
            job_title="BIM Manager",
            work_email=f"pec.{domain}@pec.it" if pec_only else email,
            email_status="verified",
            email_confidence=95,
        ),
        cid,
    )
    return cand_store.get_candidate(cid)


def _save_mb_draft(
    mb_repo: MailboxRepository,
    *,
    draft_id: str,
    candidate_id: str | None,
    to_email: str,
    draft_status: str = "draft",
    delivery_ownership: str = "SALESAI_INTERNAL",
    export_status: str = "not_exported",
    external_sent_status: str = "not_applicable",
):
    saved = mb_repo.save_draft(
        MailboxDraftRecord(
            draft_id=draft_id,
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            to_addresses=[to_email],
            subject=f"Outreach {draft_id}",
            body_plain_text="Hello BIM team",
            body_html_sanitized="<p>Hello BIM team</p>",
            candidate_id=candidate_id,
            draft_status=draft_status,
            created_by="tester",
            updated_by="tester",
        )
    )
    with mb_repo.get_connection() as conn:
        conn.execute(
            """
            UPDATE mailbox_drafts
            SET delivery_ownership = ?, export_status = ?, external_sent_status = ?
            WHERE draft_id = ?;
            """,
            (delivery_ownership, export_status, external_sent_status, draft_id),
        )
    return mb_repo.get_draft(draft_id) or saved


def test_01_unified_readiness_states_and_guards(hotfix_env):
    cand_store = hotfix_env["cand_store"]
    supp_store = hotfix_env["supp_store"]
    reg_store = hotfix_env["reg_store"]
    rev_store = hotfix_env["rev_store"]
    mb_repo = hotfix_env["mb_repo"]

    # 1. Eligible with no active draft -> draft_ready (Ready to Email)
    c_ready = _seed_ready_company(hotfix_env, "cand:ready", "Ready Eng", "ready-eng.it", "marco@ready-eng.it")
    r_ready = evaluate_candidate_readiness(c_ready, cand_store, supp_store, reg_store, rev_store)
    assert r_ready["effective_readiness"] == "draft_ready"
    assert r_ready["can_generate_draft"] is True

    # 2. Standalone draft (no candidate_id) does NOT affect c_ready
    _save_mb_draft(mb_repo, draft_id="drf_standalone", candidate_id=None, to_email="marco@ready-eng.it")
    r_ready_after = evaluate_candidate_readiness(c_ready, cand_store, supp_store, reg_store, rev_store)
    assert r_ready_after["effective_readiness"] == "draft_ready"

    # 3. Company-linked local Composer draft -> draft_created (excluded from Ready to Email)
    c_local = _seed_ready_company(hotfix_env, "cand:local", "Local Draft Co", "localdraft.com", "info@localdraft.com")
    _save_mb_draft(mb_repo, draft_id="drf_local_1", candidate_id="cand:local", to_email="info@localdraft.com")
    r_local = evaluate_candidate_readiness(c_local, cand_store, supp_store, reg_store, rev_store)
    assert r_local["effective_readiness"] == "draft_created"
    assert r_local["can_generate_draft"] is False
    assert r_local["active_draft_id"] == "drf_local_1"
    assert r_local["is_previously_contacted"] is False

    # 4. Register.it exported draft -> exported_to_register_it
    c_exp = _seed_ready_company(hotfix_env, "cand:exp", "Exported Co", "exported.co.uk", "hello@exported.co.uk")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_exp_1",
        candidate_id="cand:exp",
        to_email="hello@exported.co.uk",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exported",
        external_sent_status="exported",
    )
    r_exp = evaluate_candidate_readiness(c_exp, cand_store, supp_store, reg_store, rev_store)
    assert r_exp["effective_readiness"] == "exported_to_register_it"
    assert r_exp["can_generate_draft"] is False
    assert r_exp["active_delivery_ownership"] == "REGISTER_IT_EXTERNAL"
    assert r_exp["is_previously_contacted"] is False

    # 5. Export uncertain & interrupted (exporting) -> external_export_review_required
    c_unc = _seed_ready_company(hotfix_env, "cand:unc", "Uncertain Co", "uncertain.no", "hi@uncertain.no")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_unc_1",
        candidate_id="cand:unc",
        to_email="hi@uncertain.no",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="export_uncertain",
        external_sent_status="exported",
    )
    r_unc = evaluate_candidate_readiness(c_unc, cand_store, supp_store, reg_store, rev_store)
    assert r_unc["effective_readiness"] == "external_export_review_required"
    assert r_unc["can_generate_draft"] is False

    c_intr = _seed_ready_company(hotfix_env, "cand:intr", "Interrupted Co", "interrupted.no", "hi@interrupted.no")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_intr_1",
        candidate_id="cand:intr",
        to_email="hi@interrupted.no",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exporting",
    )
    r_intr = evaluate_candidate_readiness(c_intr, cand_store, supp_store, reg_store, rev_store)
    assert r_intr["effective_readiness"] == "external_export_review_required"

    # 6. External schedule unverified -> external_schedule_unverified
    c_sched = _seed_ready_company(hotfix_env, "cand:sched", "Scheduled Co", "sched.it", "a@sched.it")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_sched_1",
        candidate_id="cand:sched",
        to_email="a@sched.it",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exported",
        external_sent_status="external_schedule_unverified",
    )
    r_sched = evaluate_candidate_readiness(c_sched, cand_store, supp_store, reg_store, rev_store)
    assert r_sched["effective_readiness"] == "external_schedule_unverified"
    assert r_sched["is_previously_contacted"] is False

    # 7. External Sent confirmed -> sent_confirmed (and is_previously_contacted=True)
    c_sent = _seed_ready_company(hotfix_env, "cand:sent", "Sent Confirmed Co", "sentconf.it", "a@sentconf.it")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_sent_1",
        candidate_id="cand:sent",
        to_email="a@sentconf.it",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exported",
        external_sent_status="sent_confirmed",
    )
    r_sent = evaluate_candidate_readiness(c_sent, cand_store, supp_store, reg_store, rev_store)
    assert r_sent["effective_readiness"] == "sent_confirmed"
    assert r_sent["is_previously_contacted"] is True
    assert r_sent["can_generate_draft"] is False
    assert derive_company_outreach_status(c_sent, mailbox_drafts=[mb_repo.get_draft("drf_sent_1")]) == "SENT_MANUALLY_CONFIRMED"

    # 8. Discarded local-only draft restores Ready to Email (if otherwise eligible)
    assert mb_repo.discard_draft("drf_local_1", "tester") is True
    r_local_discarded = evaluate_candidate_readiness(c_local, cand_store, supp_store, reg_store, rev_store)
    assert r_local_discarded["effective_readiness"] == "draft_ready"
    assert r_local_discarded["can_generate_draft"] is True

    # 9. Discarding an externally exported draft must NOT release external ownership
    assert mb_repo.discard_draft("drf_exp_1", "tester") is True
    r_exp_discarded = evaluate_candidate_readiness(c_exp, cand_store, supp_store, reg_store, rev_store)
    assert r_exp_discarded["effective_readiness"] == "exported_to_register_it"
    assert r_exp_discarded["can_generate_draft"] is False
    assert r_exp_discarded["active_draft_active"] is False

    # 10. Multiple linked drafts -> highest precedence wins
    _save_mb_draft(mb_repo, draft_id="drf_multi_local", candidate_id="cand:multi", to_email="m@multi.it")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_multi_exp",
        candidate_id="cand:multi",
        to_email="m@multi.it",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exported",
        external_sent_status="exported",
    )
    c_multi = _seed_ready_company(hotfix_env, "cand:multi", "Multi Co", "multi.it", "m@multi.it")
    r_multi = evaluate_candidate_readiness(c_multi, cand_store, supp_store, reg_store, rev_store)
    assert r_multi["effective_readiness"] == "exported_to_register_it"

    # 11. Suppressed and PEC-only candidates retain guard precedence even with a draft
    c_supp = _seed_ready_company(hotfix_env, "cand:supp", "Suppressed Co", "supp.it", "s@supp.it", suppressed=True)
    _save_mb_draft(mb_repo, draft_id="drf_supp", candidate_id="cand:supp", to_email="s@supp.it")
    r_supp = evaluate_candidate_readiness(c_supp, cand_store, supp_store, reg_store, rev_store)
    assert r_supp["effective_readiness"] == "suppressed"

    c_pec = _seed_ready_company(hotfix_env, "cand:pec", "PEC Only Co", "peconly.it", "", pec_only=True)
    _save_mb_draft(mb_repo, draft_id="drf_pec", candidate_id="cand:pec", to_email="pec.peconly.it@pec.it")
    r_pec = evaluate_candidate_readiness(c_pec, cand_store, supp_store, reg_store, rev_store)
    assert r_pec["effective_readiness"] == "verification_required"

    # 12. Existing historical manual send retains precedence
    c_hist = _seed_ready_company(hotfix_env, "cand:hist", "Hist Co", "hist.it", "h@hist.it")
    rev_store.log_manual_outreach(
        candidate_id="cand:hist",
        recipient_email="h@hist.it",
        subject="Old email",
        logged_by="tester",
    )
    _save_mb_draft(mb_repo, draft_id="drf_hist", candidate_id="cand:hist", to_email="h@hist.it")
    r_hist = evaluate_candidate_readiness(c_hist, cand_store, supp_store, reg_store, rev_store)
    assert r_hist["effective_readiness"] == "prior_contact"


def test_02_qualified_leads_and_candidate_detail_ui_consolidation(hotfix_env):
    mb_repo = hotfix_env["mb_repo"]
    _seed_ready_company(hotfix_env, "cand:q_ready", "Alpha Ready Srl", "alphaready.it", "a@alphaready.it")
    _seed_ready_company(hotfix_env, "cand:q_draft", "Beta LocalDraft Srl", "betadraft.it", "b@betadraft.it")
    _seed_ready_company(hotfix_env, "cand:q_ext", "Gamma Exported Srl", "gammaexp.co.uk", "g@gammaexp.co.uk")

    _save_mb_draft(mb_repo, draft_id="drf_beta", candidate_id="cand:q_draft", to_email="b@betadraft.it")
    _save_mb_draft(
        mb_repo,
        draft_id="drf_gamma",
        candidate_id="cand:q_ext",
        to_email="g@gammaexp.co.uk",
        delivery_ownership="REGISTER_IT_EXTERNAL",
        export_status="exported",
        external_sent_status="exported",
    )

    with open_authenticated_test_client(hotfix_env["db_path"]) as sess:
        # All Qualified Leads retains all 3 companies regardless of draft state
        res_all = sess.client.get("/sales/leads?queue=all")
        assert res_all.status_code == 200
        assert "Alpha Ready Srl" in res_all.text
        assert "Beta LocalDraft Srl" in res_all.text
        assert "Gamma Exported Srl" in res_all.text
        assert "Draft Created" in res_all.text
        assert "Exported" in res_all.text
        assert "/sales/mail-operations/compose?candidate_id=cand:q_ready" in res_all.text
        assert "/sales/mail-operations/compose?draft_id=drf_beta" in res_all.text
        assert "/sales/mail-operations/compose?draft_id=drf_gamma" in res_all.text
        assert "Open Existing Draft" in res_all.text
        assert "View Exported Draft" in res_all.text

        # Ready to Email queue contains ONLY Alpha Ready Srl (excludes Beta & Gamma)
        res_ready = sess.client.get("/sales/leads?queue=ready_to_email")
        assert res_ready.status_code == 200
        assert "Alpha Ready Srl" in res_ready.text
        assert "Beta LocalDraft Srl" not in res_ready.text
        assert "Gamma Exported Srl" not in res_ready.text

        # Draft Created queue contains ONLY Beta LocalDraft Srl
        res_dc = sess.client.get("/sales/leads?queue=draft_created")
        assert res_dc.status_code == 200
        assert "Beta LocalDraft Srl" in res_dc.text
        assert "Alpha Ready Srl" not in res_dc.text
        assert "Gamma Exported Srl" not in res_dc.text

        # Exported queue contains ONLY Gamma Exported Srl
        res_exp = sess.client.get("/sales/leads?queue=exported")
        assert res_exp.status_code == 200
        assert "Gamma Exported Srl" in res_exp.text
        assert "Alpha Ready Srl" not in res_exp.text
        assert "Beta LocalDraft Srl" not in res_exp.text

        # Candidate Detail UI consolidation:
        # 1. Eligible without draft: Compose Email + Record External Manual Send, no legacy Stage Manual Draft form
        det_ready = sess.client.get("/sales/candidates/cand:q_ready?tab=outreach")
        assert det_ready.status_code == 200
        assert "Record External Manual Send" in det_ready.text
        assert "Mark as Sent (Thunderbird Manual Send)" not in det_ready.text
        assert "Stage Manual Draft to Review Queue" not in det_ready.text
        assert "/sales/mail-operations/compose?candidate_id=cand:q_ready" in det_ready.text

        # 2. Local draft: Open Existing Draft
        det_draft = sess.client.get("/sales/candidates/cand:q_draft?tab=outreach")
        assert det_draft.status_code == 200
        assert "Open Existing Draft" in det_draft.text
        assert "/sales/mail-operations/compose?draft_id=drf_beta" in det_draft.text

        # 3. Exported draft: View Exported Draft
        det_exp = sess.client.get("/sales/candidates/cand:q_ext?tab=outreach")
        assert det_exp.status_code == 200
        assert "View Exported Draft" in det_exp.text
        assert "/sales/mail-operations/compose?draft_id=drf_gamma" in det_exp.text

        # Zero false CRM sent/contacted mutations from draft creation or GET /sales/leads
        for cid in ("cand:q_ready", "cand:q_draft", "cand:q_ext"):
            c_after = hotfix_env["cand_store"].get_candidate(cid)
            assert c_after.historical_contact_status in (None, "", "uncontacted")
            assert not c_after.previous_outreach_detected


def test_03_unified_candidate_and_qualified_lead_work_queues(hotfix_env):
    from sales_engine.candidates.lifecycle_service import (
        CandidateLifecycleService,
        CandidateQueueType,
        project_candidate_lifecycle,
    )
    from sales_engine.leads.register_models import FieldReviewRecord

    cand_store = hotfix_env["cand_store"]
    reg_store = hotfix_env["reg_store"]
    mb_repo = hotfix_env["mb_repo"]
    lifecycle_svc = CandidateLifecycleService(cand_store)

    # 1. Qualified + partial / EXTRACTED research (NOT finalized) stays in Candidate Work Queue, NOT Ready to Email
    cid_flow = "cand:flow:e2e"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid_flow,
            company_name="Flow BIM Studio",
            company_domain="flowbim.it",
            country="Italy",
            city="Rome",
            company_tier=CompanyTier.tier_1,
            discovery_status="qualified",
            qualification_outcome="qualified_for_enrichment",
            research_status="failed",
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid_flow,
            record_number=701,
            company_name="Flow BIM Studio",
            official_website="https://flowbim.it",
            business_activities="BIM Engineering & Revit MEP",
            verification_status="EXTRACTED",
            provenance_source="operator_edited",
            priority_level="A",
        )
    )
    # Partial approval only (1 of 3 core fields) -> NOT finalized
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid_flow,
            field_name="company_name",
            review_state="OPERATOR_APPROVED",
            approved_value="Flow BIM Studio",
            value_checksum="chk1",
            source_type="operator_manual",
        )
    )
    cand_store.save_contact(
        ContactCandidate(
            contact_id="cnt_flow_1",
            first_name="Elena",
            last_name="Bianchi",
            full_name="Elena Bianchi",
            job_title="BIM Lead",
            work_email="elena@flowbim.it",
            email_status="verified",
            email_confidence=95,
        ),
        cid_flow,
    )

    st_partial = lifecycle_svc.get_candidate_lifecycle_state(cid_flow)
    assert st_partial.is_active_work is True
    assert st_partial.active_subqueue == CandidateQueueType.NEEDS_VERIFICATION

    # 2. Prior outreach before finalization -> out of Active Research queue (HISTORICAL_PENDING)
    cid_prior = "cand:prior:pre"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid_prior,
            company_name="Prior Outreach Co",
            company_domain="priorpre.it",
            discovery_status="new",
            historical_contact_status="contacted",
            previous_outreach_detected=True,
        )
    )
    assert lifecycle_svc.get_candidate_lifecycle_state(cid_prior).is_active_work is False

    # 3. Suppressed candidate -> stays out of Active Work & Ready to Email even if finalized
    c_supp = _seed_ready_company(hotfix_env, "cand:supp:q", "Supp Co", "suppq.it", "s@suppq.it", suppressed=True)
    assert lifecycle_svc.get_candidate_lifecycle_state("cand:supp:q").is_active_work is False

    # 4. Missing recipient verification -> leaves Active Work after finalization, lands in Verification Required (not Ready to Email)
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id="cand:noverif",
            company_name="No Verif Co",
            company_domain="noverif.it",
            country="Italy",
            discovery_status="qualified",
            qualification_outcome="qualified_for_enrichment",
            manual_review_decision="APPROVED",
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id="cand:noverif",
            record_number=702,
            company_name="No Verif Co",
            official_website="https://noverif.it",
            business_activities="Structural Engineering",
            verification_status="OPERATOR_REVIEWED",
            priority_level="B",
        )
    )
    assert lifecycle_svc.get_candidate_lifecycle_state("cand:noverif").is_active_work is False

    with open_authenticated_test_client(hotfix_env["db_path"]) as sess:
        # Before finalization: Flow BIM Studio IS in default /sales/candidates, NOT in default /sales/leads (Ready to Email)
        c_list = sess.client.get("/sales/candidates")
        assert c_list.status_code == 200
        assert "Flow BIM Studio" in c_list.text

        l_default = sess.client.get("/sales/leads")
        assert l_default.status_code == 200
        assert "Flow BIM Studio" not in l_default.text
        assert "No Verif Co" not in l_default.text
        assert "Supp Co" not in l_default.text

        # Simulate Finalize Research completion (OPERATOR_REVIEWED + qualified_for_enrichment + APPROVED)
        reg_rec = reg_store.get_explicit_record(cid_flow)
        reg_rec.verification_status = "OPERATOR_REVIEWED"
        reg_store.save_record(reg_rec)
        c_obj = cand_store.get_by_id(cid_flow)
        c_obj.manual_review_decision = "APPROVED"
        cand_store.save_candidate(c_obj)

        # Now Flow BIM Studio leaves default /sales/candidates (but remains in ?queue=all) and enters default /sales/leads (Ready to Email)!
        assert lifecycle_svc.get_candidate_lifecycle_state(cid_flow).is_active_work is False
        c_after_fin = sess.client.get("/sales/candidates")
        assert "Flow BIM Studio" not in c_after_fin.text
        c_all = sess.client.get("/sales/candidates?queue=all")
        assert "Flow BIM Studio" in c_all.text

        l_ready = sess.client.get("/sales/leads")
        assert "Flow BIM Studio" in l_ready.text

        # Save Draft -> moves from default Ready to Email to Draft Created
        _save_mb_draft(mb_repo, draft_id="drf_flow_e2e", candidate_id=cid_flow, to_email="elena@flowbim.it")
        l_after_draft = sess.client.get("/sales/leads")
        assert "Flow BIM Studio" not in l_after_draft.text
        assert "No companies currently match" in l_after_draft.text
        assert "Draft Created" in l_after_draft.text

        l_dc = sess.client.get("/sales/leads?queue=draft_created")
        assert "Flow BIM Studio" in l_dc.text

        # Exported -> moves from Draft Created to Exported
        with mb_repo.get_connection() as conn:
            conn.execute(
                """
                UPDATE mailbox_drafts
                SET delivery_ownership = 'REGISTER_IT_EXTERNAL',
                    export_status = 'exported',
                    external_sent_status = 'exported'
                WHERE draft_id = 'drf_flow_e2e';
                """
            )
        assert "Flow BIM Studio" not in sess.client.get("/sales/leads?queue=draft_created").text
        assert "Flow BIM Studio" in sess.client.get("/sales/leads?queue=exported").text

        # Actual Sent Confirmation -> moves to Sent / Previously Contacted, excluded from Ready to Email / Exported
        with mb_repo.get_connection() as conn:
            conn.execute(
                """
                UPDATE mailbox_drafts
                SET external_sent_status = 'sent_confirmed'
                WHERE draft_id = 'drf_flow_e2e';
                """
            )
        assert "Flow BIM Studio" not in sess.client.get("/sales/leads").text
        assert "Flow BIM Studio" not in sess.client.get("/sales/leads?queue=exported").text
        assert "Flow BIM Studio" in sess.client.get("/sales/leads?queue=previously_contacted").text

        # Explicit Research Reopening (REOPENED) brings candidate back into Candidate Work Queue without deleting records
        c_reopen = cand_store.get_by_id("cand:noverif")
        c_reopen.manual_review_decision = "REOPENED"
        cand_store.save_candidate(c_reopen)
        assert lifecycle_svc.get_candidate_lifecycle_state("cand:noverif").is_active_work is True
        assert "No Verif Co" in sess.client.get("/sales/candidates").text
