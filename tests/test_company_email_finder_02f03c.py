"""
tests/test_company_email_finder_02f03c.py
PHASE-02F-03C: Focused synthetic QA for Read-Only Company & Email Finder.
"""

from __future__ import annotations

import json
from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.company_email_finder import search_companies_and_emails
from sales_engine.candidates.models import CandidateCompany
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord, MailboxFolderRecord, MailboxMessageRecord
from sales_engine.research.domain_migration import DomainMigrationStore
from tests.support.authenticated_client import open_authenticated_test_client


def test_finder_exact_email_alias_dedup_rejected_isolation_and_ambiguity(tmp_path: Path):
    db_path = str(tmp_path / "finder.db")
    cand_store = CandidateStore(db_path=db_path)
    mb_repo = MailboxRepository(db_path=db_path)
    dm_store = DomainMigrationStore(db_path=db_path)

    mb_repo.apply_migrations()
    mb_repo.save_account(
        MailboxAccountRecord(
            account_id="acc_info_com",
            email_address="info@pybim.com",
            display_name="pyBIM Info",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="smtps.register.it",
            smtp_port=465,
            username="info@pybim.com",
            credential_ref="env:TEST",
        )
    )

    cid_a = "cand:domain:bhive-old.fr"
    cand_store.save_candidate(CandidateCompany(candidate_id=cid_a, company_name="B-HIVE SAS", company_domain="bhive-old.fr", country="France", historical_contact_status="contacted"))
    dm_store.apply_manual_domain_correction(
        candidate_id=cid_a,
        proposed_website="https://bhive-new.group/",
        correction_type="VERIFIED_MIGRATION",
        reason="Verified migration",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )

    # Same RFC Message-ID in mailbox_messages (sent) AND historical_sent_emails -> must count as 1, not 2!
    mb_repo.save_folder(MailboxFolderRecord(folder_id="fld_sent_com", account_id="acc_info_com", folder_name="Sent", folder_role="sent"))
    mb_repo.save_message(
        MailboxMessageRecord(
            message_id="msg_1",
            account_id="acc_info_com",
            folder_role="sent",
            folder_id="fld_sent_com",
            direction="outbound",
            imap_uid=10,
            imap_uidvalidity=1,
            rfc_message_id="<rfc-123@pybim.com>",
            from_address="info@pybim.com",
            to_addresses=["luc@bhive-old.fr"],
            subject="BIM Collaboration",
            date_utc="2026-10-01T09:00:00Z",
        )
    )
    with cand_store._get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS historical_sent_emails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                sender_account TEXT NOT NULL,
                from_address TEXT NOT NULL,
                to_address TEXT NOT NULL,
                recipient_emails_json TEXT NOT NULL,
                sent_date TEXT,
                subject TEXT,
                source_file TEXT NOT NULL,
                source_sheet TEXT NOT NULL,
                matched_candidate_id TEXT,
                matched_company_name TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO historical_sent_emails
            (message_id, thread_id, sender_account, from_address, to_address, recipient_emails_json,
             sent_date, subject, source_file, source_sheet, matched_candidate_id, matched_company_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "<rfc-123@pybim.com>", "thr_1", "info@pybim.com", "info@pybim.com",
                "luc@bhive-old.fr", json.dumps(["luc@bhive-old.fr", "team@bhive-new.group"]),
                "2026-10-01", "BIM Collaboration", "hist.xlsx", "Sent", cid_a, "B-HIVE SAS",
            ),
        )
        # Second row with malformed recipient_emails_json & missing optional sent_date/subject
        conn.execute(
            """
            INSERT INTO historical_sent_emails
            (message_id, thread_id, sender_account, from_address, to_address, recipient_emails_json,
             sent_date, subject, source_file, source_sheet, matched_candidate_id, matched_company_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "<rfc-unmatched@pybim.com>", "thr_2", "info@pybim.com", "info@pybim.com",
                "cc@unmatched-eng.it", "{malformed-json", None, None, "hist.xlsx", "Sent", None, "Unmatched Eng Srl",
            ),
        )
        conn.commit()

    # Draft / exported draft must NOT be counted as a sent email
    mb_repo.save_draft(
        MailboxDraftRecord(
            draft_id="drf_not_sent",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            to_addresses=["luc@bhive-new.group"],
            subject="Draft Only",
            body_plain_text="Draft",
            candidate_id=cid_a,
            draft_status="draft",
            export_status="exported",
            created_by="operator",
            updated_by="operator",
        )
    )

    # Exact email lookup finds migrated company with deduplicated count == 1 and reply_status == UNKNOWN
    res_em = search_companies_and_emails(query="luc@bhive-old.fr", db_path=db_path)
    assert res_em["total"] == 1
    r0 = res_em["results"][0]
    assert r0["candidate_id"] == cid_a
    assert r0["confirmed_outreach_count"] == 1
    assert r0["reply_status"] == "UNKNOWN"
    assert r0["sending_mailboxes"] == ["info@pybim.com"]
    assert "team@bhive-new.group" in r0["recipient_emails"]

    # Secondary recipient inside recipient_emails_json also resolves to cid_a
    assert search_companies_and_emails(query="team@bhive-new.group", db_path=db_path)["results"][0]["candidate_id"] == cid_a

    # Malformed recipient_emails_json & missing optional fields still work cleanly via to_address
    res_mal = search_companies_and_emails(query="cc@unmatched-eng.it", db_path=db_path)
    assert res_mal["total"] == 1
    assert res_mal["results"][0]["company_name"] == "Unmatched Eng Srl"
    assert res_mal["results"][0]["recipient_emails"] == ["cc@unmatched-eng.it"]

    # Historical alias and RFC Message-ID also resolve to cid_a
    assert search_companies_and_emails(query="bhive-old.fr", db_path=db_path)["results"][0]["candidate_id"] == cid_a
    assert search_companies_and_emails(query="<rfc-123@pybim.com>", db_path=db_path)["results"][0]["candidate_id"] == cid_a

    # INCORRECT_REJECTED isolation: Studio Trovato rejected domain must NOT link to Studio Trovato
    cid_t = "cand:domain:trovato-wrong.it"
    cand_store.save_candidate(CandidateCompany(candidate_id=cid_t, company_name="Studio Trovato", company_domain="trovato-wrong.it", country="Italy"))
    dm_store.apply_manual_domain_correction(
        candidate_id=cid_t,
        proposed_website="https://trovato-real.it/",
        correction_type="WRONG_INITIAL_DOMAIN",
        reason="Wrong initial",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )
    assert search_companies_and_emails(query="trovato-wrong.it", db_path=db_path)["total"] == 0

    # Ambiguous company name returns multiple matches without merging
    cand_store.save_candidate(CandidateCompany(candidate_id="cand:domain:alpha-eng.it", company_name="Alpha Engineering Srl", company_domain="alpha-eng.it", country="Italy"))
    cand_store.save_candidate(CandidateCompany(candidate_id="cand:domain:alpha-eng.de", company_name="Alpha Engineering GmbH", company_domain="alpha-eng.de", country="Germany"))
    res_amb = search_companies_and_emails(query="Alpha Engineering", db_path=db_path)
    assert res_amb["total"] == 2


def test_finder_ui_readonly_and_candidate_detail_link(tmp_path: Path):
    db_file = tmp_path / "ui_finder.db"
    cid = "cand:domain:finder-ui.it"
    with open_authenticated_test_client(db_file, role="operator") as sess:
        cand_store = CandidateStore(db_path=str(db_file))
        cand_store.save_candidate(CandidateCompany(candidate_id=cid, company_name="Finder UI Srl", company_domain="finder-ui.it", country="Italy", historical_contact_status="contacted"))
        mb_repo = MailboxRepository(db_path=str(db_file))
        mb_repo.apply_migrations()
        mb_repo.save_account(MailboxAccountRecord(account_id="acc_info_it", email_address="info@pybim.it", display_name="pyBIM IT", imap_host="imap.register.it", imap_port=993, smtp_host="smtps.register.it", smtp_port=465, username="info@pybim.it", credential_ref="env:TEST"))
        mb_repo.save_folder(MailboxFolderRecord(folder_id="fld_sent_it", account_id="acc_info_it", folder_name="Sent", folder_role="sent"))
        mb_repo.save_message(
            MailboxMessageRecord(
                message_id="msg_ui_1",
                account_id="acc_info_it",
                folder_role="sent",
                folder_id="fld_sent_it",
                direction="outbound",
                imap_uid=1,
                imap_uidvalidity=1,
                rfc_message_id="<ui-1@pybim.it>",
                from_address="info@pybim.it",
                to_addresses=["marco@finder-ui.it"],
                subject="Follow-up BIM",
                date_utc="2026-11-01T10:00:00Z",
            )
        )

        resp = sess.client.get("/sales/finder?q=marco@finder-ui.it")
        assert resp.status_code == 200
        assert "Finder UI Srl" in resp.text
        assert f"/sales/candidates/{cid}" in resp.text
        assert "CONFIRMED_MAILBOX_SENT" in resp.text
        assert "UNKNOWN" in resp.text
        # OP-08: Companies & Research dropdown exposes /sales/finder
        assert 'href="/sales/finder"' in resp.text


def test_finder_op06_dedup_projection_vs_distinct_emails(tmp_path: Path):
    db_path = str(tmp_path / "op06_finder.db")
    cand_store = CandidateStore(db_path=db_path)
    mb_repo = MailboxRepository(db_path=db_path)
    mb_repo.apply_migrations()
    mb_repo.save_account(
        MailboxAccountRecord(
            account_id="acc_it",
            email_address="info@pybim.it",
            display_name="pyBIM IT",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="smtps.register.it",
            smtp_port=465,
            username="info@pybim.it",
            credential_ref="env:TEST",
        )
    )
    mb_repo.save_folder(MailboxFolderRecord(folder_id="fld_sent", account_id="acc_it", folder_name="Sent", folder_role="sent"))

    cid = "cand:domain:verificaprogettibim.it"
    cand_store.save_candidate(CandidateCompany(candidate_id=cid, company_name="EN3 Srl", company_domain="verificaprogettibim.it", country="Italy"))

    # 1 confirmed sent email + 1 undated derived outreach projection -> count MUST be 1
    mb_repo.save_message(
        MailboxMessageRecord(
            message_id="msg_en3_1",
            account_id="acc_it",
            folder_role="sent",
            folder_id="fld_sent",
            direction="outbound",
            imap_uid=1,
            imap_uidvalidity=1,
            rfc_message_id="<en3-1@pybim.it>",
            from_address="info@pybim.it",
            to_addresses=["milano@verificaprogettibim.it"],
            subject="Supporto BIM",
            date_utc="2026-12-02T08:11:00+00:00",
        )
    )
    with cand_store._get_connection() as conn:
        conn.execute(
            """
            INSERT INTO historical_outreach_events (event_id, candidate_id, contact_email, contacted_at, reply_status)
            VALUES (?, ?, ?, NULL, NULL);
            """,
            (f"outreach:{cid}:abc123", cid, "milano@verificaprogettibim.it"),
        )
        conn.commit()

    res1 = search_companies_and_emails(query="milano@verificaprogettibim.it", db_path=db_path)
    assert res1["total"] == 1
    assert res1["results"][0]["confirmed_outreach_count"] == 1

    # Add a genuinely distinct second email to the same recipient -> count MUST be 2
    mb_repo.save_message(
        MailboxMessageRecord(
            message_id="msg_en3_2",
            account_id="acc_it",
            folder_role="sent",
            folder_id="fld_sent",
            direction="outbound",
            imap_uid=2,
            imap_uidvalidity=1,
            rfc_message_id="<en3-2@pybim.it>",
            from_address="info@pybim.it",
            to_addresses=["milano@verificaprogettibim.it"],
            subject="Follow-up BIM",
            date_utc="2026-12-10T09:00:00+00:00",
        )
    )
    res2 = search_companies_and_emails(query="milano@verificaprogettibim.it", db_path=db_path)
    assert res2["results"][0]["confirmed_outreach_count"] == 2

    # Same recipient, same date, same subject, but different RFC Message-ID / different sending mailbox -> count MUST be 3
    mb_repo.save_account(
        MailboxAccountRecord(
            account_id="acc_com",
            email_address="info@pybim.com",
            display_name="pyBIM COM",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="smtps.register.it",
            smtp_port=465,
            username="info@pybim.com",
            credential_ref="env:TEST",
        )
    )
    mb_repo.save_folder(MailboxFolderRecord(folder_id="fld_sent_com2", account_id="acc_com", folder_name="Sent", folder_role="sent"))
    mb_repo.save_message(
        MailboxMessageRecord(
            message_id="msg_en3_3",
            account_id="acc_com",
            folder_role="sent",
            folder_id="fld_sent_com2",
            direction="outbound",
            imap_uid=3,
            imap_uidvalidity=1,
            rfc_message_id="<en3-3@pybim.com>",
            from_address="info@pybim.com",
            to_addresses=["milano@verificaprogettibim.it"],
            subject="Follow-up BIM",
            date_utc="2026-12-10T11:00:00+00:00",
        )
    )
    res3 = search_companies_and_emails(query="milano@verificaprogettibim.it", db_path=db_path)
    assert res3["results"][0]["confirmed_outreach_count"] == 3
    assert set(res3["results"][0]["sending_mailboxes"]) == {"info@pybim.it", "info@pybim.com"}
