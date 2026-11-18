"""Inbox regression tests that run with the Python standard library alone."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

# mailcrm imports the Postgres adapter, but these unit tests exercise only the
# classifier/Maildir operations. A tiny stand-in keeps local QA dependency-free.
fake_db = types.ModuleType("backend.tools.mail_db")
fake_db.get_row = lambda _mid: None
fake_db.delete_paths = lambda _ids: 0
sys.modules.setdefault("backend.tools.mail_db", fake_db)

from backend.tools import mailcrm, mailcrm_ui  # noqa: E402

import contextlib


@contextlib.contextmanager
def _default_keywords():
    """Force mailcrm.classify onto DEFAULT_KEYWORDS by pointing KEYWORDS_FILE at a path that
    does not exist — so the classifier LOGIC is tested deterministically, independent of the
    live, owner-editable uploads/mail_keywords.json."""
    orig_file, orig_cache = mailcrm.KEYWORDS_FILE, mailcrm._KEYWORDS_CACHE
    mailcrm.KEYWORDS_FILE = Path(tempfile.gettempdir()) / "no_such_mail_keywords_xyz.json"
    mailcrm._KEYWORDS_CACHE = {"mtime": None, "rules": None}
    try:
        yield
    finally:
        mailcrm.KEYWORDS_FILE, mailcrm._KEYWORDS_CACHE = orig_file, orig_cache


class ClassifierTests(unittest.TestCase):
    def test_application_ack_with_generic_next_steps_is_not_interview(self):
        body = ("We received your application and our recruiting team is screening it. "
                "We will contact you about next steps if your experience is a match.")
        self.assertEqual(mailcrm.classify("Application received", body), "ack")

    def test_russian_application_ack_is_not_interview(self):
        body = "Ваш отклик принят. Мы рассмотрим заявку и сообщим о следующем этапе."
        self.assertEqual(mailcrm.classify("Заявка принята", body), "ack")

    def test_explicit_interview_invitation(self):
        body = "We would like to schedule an interview. Please select a time that works."
        with _default_keywords():
            self.assertEqual(mailcrm.classify("Next steps", body), "interview")

    def test_explicit_offer(self):
        self.assertEqual(mailcrm.classify("Offer letter", "We are pleased to offer you the role."),
                         "offer")

    def test_negated_interview_is_rejection(self):
        body = "Unfortunately, we will not be moving forward to an interview."
        self.assertEqual(mailcrm.classify("Your application", body), "rejection")

    def test_saved_keywords_replace_defaults_and_apply_immediately(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(mailcrm, "KEYWORDS_FILE", Path(td) / "keywords.json"):
            old_cache = dict(mailcrm._KEYWORDS_CACHE)
            try:
                mailcrm._KEYWORDS_CACHE.update({"mtime": None, "rules": None})
                mailcrm.save_keyword_rules({
                    "offer": ["golden ticket"], "rejection": ["red light"],
                    "interview": ["calendar link"], "ack": ["application logged"],
                })
                self.assertEqual(mailcrm.classify("Your golden ticket", "Hello"), "offer")
                self.assertEqual(mailcrm.classify("Next", "Here is your calendar link"),
                                 "interview")
                self.assertEqual(mailcrm.classify("Offer letter", "Old default removed"), "other")
            finally:
                mailcrm._KEYWORDS_CACHE.clear()
                mailcrm._KEYWORDS_CACHE.update(old_cache)

    def test_classifier_checks_beyond_the_visible_snippet(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "candidate"
            (root / "new").mkdir(parents=True)
            path = root / "new" / "long-message"
            msg = EmailMessage()
            msg["From"] = "Recruiter <recruiter@example.com>"
            msg["To"] = "candidate@example.com"
            msg["Subject"] = "Next step"
            msg["Received"] = "from mx.example.com by mail.takhet.com (Postfix)"
            msg.set_content(("ordinary update " * 30) + " schedule an interview")
            path.write_bytes(msg.as_bytes())
            box = {"id": "p1", "email": "candidate@example.com", "name": "Candidate",
                   "maildir": str(root)}
            with patch.object(mailcrm, "candidates", return_value=[box]), _default_keywords():
                row = mailcrm.build_index_row(str(path), 0)
            self.assertNotIn("schedule an interview", row["snippet"])
            self.assertEqual(row["kind"], "interview")


    def test_inbound_without_received_header_is_not_a_signal(self):
        # A file dropped straight into the Maildir (no Postfix `Received:`) — e.g. a locally
        # injected fake «Offer of Employment» — must never count as an offer.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "candidate"
            (root / "new").mkdir(parents=True)
            path = root / "new" / "fake-offer"
            msg = EmailMessage()
            msg["From"] = "TA <talentacquisition@example.com>"
            msg["To"] = "candidate@example.com"
            msg["Subject"] = "Offer of Employment"
            msg.set_content("We are pleased to offer you the position.")
            path.write_bytes(msg.as_bytes())
            box = {"id": "p1", "email": "candidate@example.com", "name": "Candidate",
                   "maildir": str(root)}
            with patch.object(mailcrm, "candidates", return_value=[box]), _default_keywords():
                row = mailcrm.build_index_row(str(path), 0)
                self.assertEqual(row["kind"], "other")
                del msg["To"]
                msg["To"] = "candidate@example.com"
                msg["Received"] = "from mx.example.com by mail.takhet.com (Postfix)"
                path.write_bytes(msg.as_bytes())
                self.assertEqual(mailcrm.build_index_row(str(path), 0)["kind"], "offer")

    def test_negated_and_conditional_phrases_are_neutralised(self):
        with _default_keywords():
            # «not a formal offer of employment» + a zoom/hiring invite → not an offer
            self.assertNotEqual(mailcrm.classify(
                "Job Opportunity", "This email is an advertisement and not a formal offer of "
                "employment. All interviews remain contingent."), "offer")
            # describing a FUTURE offer letter inside a phone-interview blast → interview
            self.assertEqual(mailcrm.classify(
                "Phone interview Tomorrow", "Reply so I can schedule an interview. If you accept the job "
                "you will get emails: - TP offer letter - fingerprint."), "interview")
            # «disregard if you are unable to move forward» is not a rejection
            self.assertEqual(mailcrm.classify(
                "We are hiring", "Disregard this message if you are unable to move forward with "
                "a start date. Use the link to schedule your interview."), "interview")
            # an ack that only promises to reach out later is an ack, not an invite
            self.assertEqual(mailcrm.classify(
                "Thank you for applying!", "If a good fit, we will reach out to schedule an "
                "interview."), "ack")
            # real signals still win
            self.assertEqual(mailcrm.classify("Offer", "Please sign your offer letter."), "offer")
            self.assertEqual(mailcrm.classify("Update", "We are unable to move forward with "
                                              "your application."), "rejection")


class ReplyUiTests(unittest.TestCase):
    def test_reply_data_survives_quotes_without_inline_javascript(self):
        page = mailcrm_ui.render_thread({
            "mailbox": "candidate@example.com",
            "candidate": "Candidate",
            "subject": 'Recruiter\'s "next" step',
            "messages": [{
                "id": "abc", "from_email": "recruiter@example.com",
                "from_name": "Recruiter", "message_id": "<id'quoted@example.com>",
                "subject": "Subject", "plain": "Hello", "outbound": False,
            }],
        })
        self.assertIn('reply-btn reply-action', page)
        self.assertNotIn('onclick="reply(', page)
        self.assertIn("Recruiter&#x27;s &quot;next&quot; step", page)
        self.assertIn("document.querySelectorAll('.reply-action')", page)

    def test_candidate_search_is_available_on_desktop_and_preserves_filter(self):
        page = mailcrm_ui.render_candidates(
            [{"name": "Dinara", "email": "dinara@example.com", "unread": 0}],
            counts={"interview": 1}, active_filter="interview", total=539,
            query="dinara", has_more=1,
        )
        self.assertIn('class="candidate-tools"', page)
        self.assertIn('value="dinara"', page)
        self.assertIn('name="filter" value="interview"', page)
        self.assertIn('filter=interview&amp;q=dinara', page)

    def test_mobile_filter_is_a_compact_button_plus_modal(self):
        # On mobile the stage funnel + keyword editor are unified into one modal opened by a
        # compact «Фильтр» button; the desktop chip slider still renders in the HTML for the
        # swap. keyword_rules pre-fills the modal's textareas.
        page = mailcrm_ui.render_candidates([], total=0,
                                            keyword_rules={"interview": ["звонок"]})
        self.assertIn('class="filter-btn"', page)              # compact mobile trigger
        self.assertIn('id="filterModal"', page)                # unified filter modal
        self.assertIn('class="fm-stages"', page)               # stage picker inside it
        self.assertIn("openFilter(", page)                     # opens the modal
        self.assertIn("звонок", page)                          # keyword rules pre-filled
        self.assertIn(".funnel{display:none;}", page)          # chips hidden on mobile
        self.assertIn('data-filter-list="mbxlist"', page)      # desktop chips still present
        thread = mailcrm_ui.render_thread({"messages": []})
        # Gmail-style message view: back icon + delete icon (top), reply bar (bottom)
        self.assertIn('class="iconbtn"', thread)               # back
        self.assertIn('reply-btn reply-action', thread)        # reply (bottom bar)
        self.assertIn('iconbtn danger delete-action', thread)  # delete (trash icon)

    def test_inbox_duplicates_stage_funnel_and_preserves_context(self):
        page = mailcrm_ui.render_inbox(
            [], {"unread": 2, "candidates": 10}, q="openai",
            mailbox="candidate@example.com", stage="interview",
            stage_counts={"all": 8, "sent": 1, "ack": 3, "interview": 2,
                          "offer": 1, "rejection": 1},
        )
        self.assertIn('data-filter-list="maillist"', page)
        self.assertIn('class="fbtn active"', page)
        self.assertIn('stage=offer&amp;q=openai&amp;mailbox=candidate%40example.com', page)
        self.assertIn('href="/mail/keywords"', page)
        self.assertIn("Фильтруем…", page)

    def test_keyword_settings_expose_one_editable_field_per_category(self):
        page = mailcrm_ui.render_keyword_settings(mailcrm.DEFAULT_KEYWORDS)
        for kind in ("interview", "offer", "rejection", "ack"):
            self.assertIn(f'name="{kind}"', page)
        self.assertIn("Сохранить и пересчитать", page)


class DeleteThreadTests(unittest.TestCase):
    @staticmethod
    def _write_message(path: Path, subject: str) -> None:
        msg = EmailMessage()
        msg["From"] = "Recruiter <recruiter@example.com>"
        msg["To"] = "candidate@example.com"
        msg["Subject"] = subject
        msg["Message-ID"] = f"<{path.name}@example.com>"
        msg.set_content("Body")
        path.write_bytes(msg.as_bytes())

    def test_delete_moves_whole_thread_to_recoverable_trash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "candidate"
            (root / "new").mkdir(parents=True)
            (root / "cur").mkdir()
            first = root / "new" / "one"
            second = root / "cur" / "two:2,S"
            self._write_message(first, "Interview update")
            self._write_message(second, "Re: Interview update")
            box = {"id": "p1", "email": "candidate@example.com", "name": "Candidate",
                   "maildir": str(root)}
            deleted = []
            with patch.object(mailcrm, "candidates", return_value=[box]), \
                 patch.object(mailcrm.mail_db, "get_row", return_value=None), \
                 patch.object(mailcrm.mail_db, "delete_paths",
                              side_effect=lambda ids: deleted.extend(ids) or len(ids)):
                result = mailcrm.delete_thread(mailcrm._pid(str(first)))

            self.assertTrue(result["ok"])
            self.assertTrue(result["recoverable"])
            self.assertEqual(result["deleted"], 2)
            self.assertFalse(first.exists())
            self.assertFalse(second.exists())
            self.assertEqual(len(list((root / ".Trash" / "cur").iterdir())), 2)
            self.assertEqual(len(deleted), 2)

    def test_trashed_message_is_never_reindexed(self):
        # delete_thread moves a thread into .Trash/cur; build_index_row MUST return None for
        # any file inside a hidden Maildir subfolder, else the inotify watcher (whose .Trash/cur
        # leaf is literally named "cur") would resurrect a just-deleted thread. Guard fires
        # before opening the file, so the path need not exist.
        for hidden in (".Trash", ".Sent", ".Drafts", ".Junk"):
            p = f"/var/mail/vhosts/takhet.com/dinara.baibekova/{hidden}/cur/1:2,ST"
            self.assertIsNone(mailcrm.build_index_row(p, 1),
                              f"{hidden} message must not be indexed")


if __name__ == "__main__":
    unittest.main()
