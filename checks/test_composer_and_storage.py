import os
import unittest
from concurrent.futures import Future
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from sigma_mail.action_trace import begin_action
from sigma_mail.composer import ComposerWindow
from sigma_mail.inbox_cache import InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.local_draft_controller import LocalDraftController
from sigma_mail.models import (
    Draft, FieldError, Folder, MailTemplate, SendResult, StorageFailure, Submission,
)
from sigma_mail.template_controller import TemplateController
from sigma_mail.validation import validate_submission
from sigma_mail.widgets import MailboxWindow


class ComposerAndStorageChecks(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "mail.sqlite3"

    def test_send_completes_after_recording_acceptance_while_sent_readback_waits(self):
        account = "owner@example.org"
        draft = Draft("draft", account, to="recipient@example.org", body="Private fixture body")
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(account)

        started = Event()
        release = Event()
        reconciled = Event()

        def find_sent(*_):
            started.set()
            if not release.wait(5):
                self.fail("Sent readback was not released.")
            return "101"

        inbox = Mock()
        inbox.list_folders.return_value = (Folder("gmail:Sent", "Sent", role="sent"),)
        inbox.find_sent.side_effect = find_sent
        smtp = Mock()
        smtp.mail.return_value = (250, b"accepted")
        smtp.rcpt.return_value = (250, b"accepted")
        smtp.docmd.return_value = (354, b"continue")
        smtp.getreply.return_value = (250, b"accepted")
        with (
            closing(InboxService(self.path, connect=lambda: nullcontext(inbox))) as service,
            patch.object(service, "_password_for", return_value="fixture-password"),
            patch("sigma_mail.inbox_service.gmail_session", return_value=nullcontext(smtp)),
            patch.dict(os.environ, {"SIGMA_MAIL_ACTION_TRACE": "1"}),
            self.assertLogs("sigma_mail.action_trace", level="INFO") as logged,
        ):
            try:
                trace = begin_action("send")
                result = service.send_draft(draft, None, trace=trace, on_sent_reconciled=reconciled.set).result(3)
                self.assertEqual(result.submission.state, "accepted")
                self.assertTrue(started.wait(3))
                self.assertFalse(reconciled.is_set())
                snapshot = service.snapshot().result(3)
                self.assertEqual(snapshot.drafts, ())
                self.assertIsNone(snapshot.sent[0].gmail_message_id)
            finally:
                release.set()
            self.assertTrue(reconciled.wait(3))
            self.assertEqual(service.snapshot().result(3).sent[0].gmail_message_id, "101")
        log = "\n".join(logged.output)
        for stage in ("button_click", "action_submitted", "worker_start", "smtp_response", "cache_write_start", "sent_readback_start"):
            self.assertIn(f"stage={stage}", log)
        for value in (account, draft.to, draft.body, "fixture-password"):
            self.assertNotIn(value, log)
        smtp.send.assert_called_once()

    def test_invalid_recipient(self):
        result = validate_submission(Draft("draft", "", to="james.com"))
        self.assertIsInstance(result, FieldError)
        self.assertEqual(result.field, "to")

    def test_composer_closes_only_when_accepted_and_recorded(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        draft = Draft("draft", "", to="recipient@example.org", body="Message")
        cases = (
            ("accepted", "", True),
            ("accepted", "Could not record the outcome locally.", False),
            ("failed", "", False),
            ("uncertain", "", False),
        )
        for state, error, closes in cases:
            with self.subTest(state=state, error=error):
                result = Future()
                service = Mock()
                service.send_draft.return_value = result
                window = ComposerWindow(None, demo=False)
                controller = LocalDraftController(service, window, draft, saved=False)
                statuses = []
                closed = []
                controller.submitted.connect(statuses.append)
                window.closed.connect(lambda: closed.append(True))
                window.show()
                window.send_button.click()
                service.send_draft.assert_called_once_with(draft, None, trace=None, on_sent_reconciled=None)
                self.assertTrue(window.isVisible())
                result.set_result(SendResult(
                    submission=Submission(state, f"Gmail result: {state}."),
                    error=error,
                    saved_draft=draft,
                    blocked=state != "failed",
                ))
                app.processEvents()
                self.assertEqual(bool(closed), closes)
                self.assertEqual(statuses, ["Gmail result: accepted."] if closes else [])
                if not closes:
                    self.assertTrue(window.isVisible())
                    self.assertEqual(window.body_field.toPlainText(), draft.body)
                    window.close()

    def test_draft_reopens_and_saves_in_place(self):
        draft = Draft("draft", "", to="unfinished@", subject="Notes", body="First")
        with closing(InboxCache(self.path)) as cache:
            cache.save_draft(draft)

        edited = replace(draft, body="Next")
        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.read_draft(draft.id), draft)
            cache.save_draft(edited)
            self.assertEqual(cache.read_draft(draft.id), edited)
            self.assertEqual(len(cache.snapshot().drafts), 1)

    def test_confirmed_draft_deletion_persists_offline(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        draft = Draft("draft", "", subject="Notes", body="Delete this draft")
        keep = Draft("keep", "", subject="Keep this draft")
        connect = Mock()

        def wait_for(condition):
            until = monotonic() + 5
            while monotonic() < until:
                app.processEvents()
                if condition():
                    return
                sleep(0.01)
            self.fail("The mailbox did not show the expected drafts.")

        with closing(InboxService(self.path, connect=connect)) as service:
            service.save_draft(draft).result(5)
            service.save_draft(keep).result(5)
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller.start()
            window.show()
            wait_for(lambda: window.folders.count() > 0)
            window.select_folder("drafts")
            (item,) = window.messages.findItems("Notes", Qt.MatchFlag.MatchExactly, 1)
            window.messages.setCurrentItem(item)
            wait_for(window.delete_draft_action.isEnabled)
            self.assertTrue(window.delete_draft_button.isVisible())

            with patch.object(window, "confirm_draft_deletion", return_value=False) as confirm:
                window.delete_draft_button.click()
                confirm.assert_called_once_with(draft.subject)
            self.assertEqual(service.read_draft(draft.id).result(5), draft)

            with patch.object(window, "confirm_draft_deletion", return_value=True):
                window.delete_draft_button.click()
            wait_for(lambda: window.messages.topLevelItemCount() == 1)
            self.assertEqual(window.messages.topLevelItem(0).text(1), keep.subject)
            self.assertFalse(window.delete_draft_button.isVisible())
            window.close()

        connect.assert_not_called()
        with closing(InboxCache(self.path)) as cache:
            self.assertIsNone(cache.read_draft(draft.id))
            self.assertEqual(cache.read_draft(keep.id), keep)

    def test_delete_draft_preserves_locked_submissions_and_newer_edits(self):
        accepted = Draft("sent", "", subject="Accepted mail")
        uncertain = Draft("uncertain", "", subject="Possibly sent")
        pending = Draft("pending", "", subject="Submitting")
        editable = Draft("draft", "", body="Newer edit")
        with closing(InboxCache(self.path)) as cache:
            for draft in (accepted, uncertain, pending, editable):
                cache.save_draft(draft)
            for draft in (accepted, uncertain, pending):
                cache.begin_submission(draft.id, draft, f"<{draft.id}@example.org>")
            cache.record_submission(accepted.id, Submission("accepted", "Accepted"))
            cache.record_submission(uncertain.id, Submission("uncertain", "Unknown"))

        with closing(InboxService(self.path)) as service:
            for draft in (accepted, uncertain, pending, replace(editable, body="Old edit")):
                self.assertIsInstance(service.delete_draft(draft).result(5), StorageFailure)
            self.assertEqual(service.read_draft(editable.id).result(5), editable)
            snapshot = service.snapshot().result(5)
            self.assertEqual({mail.id for mail in snapshot.sent}, {accepted.id})
            self.assertEqual(
                {mail.id for mail in snapshot.drafts if mail.submission_locked},
                {uncertain.id, pending.id},
            )

    def test_templates_can_be_saved_edited_reopened_and_deleted(self):
        template = MailTemplate("reply", "Reply", "Hello", "Thanks")
        with closing(InboxCache(self.path)) as cache:
            cache.save_template(template, create=True)

        edited = replace(template, name="Short reply", body="Thank you")
        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.list_templates(), (template,))
            cache.save_template(edited, create=False)

        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.list_templates(), (edited,))
            cache.delete_template(template.id)
        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.list_templates(), ())

    def test_applying_template_preserves_recipients_and_saved_content(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.app = QApplication.instance() or QApplication([])
        template = MailTemplate("reply", "Reply", "Hello", "Thanks")
        draft = Draft(
            "draft", "", to="a@example.org", cc="b@example.org", bcc="c@example.org"
        )
        with closing(InboxService(self.path)) as service:
            service.save_template(template, "other@example.org", create=True).result(5)
            saved = service.list_templates().result(5)
            composer = ComposerWindow(None, demo=False)
            composer.to_field.setText(draft.to)
            composer.cc_field.setText(draft.cc)
            composer.bcc_field.setText(draft.bcc)
            composer.set_content("Old subject", "Old body")
            controller = TemplateController(service, composer)
            controller._loaded(saved)
            with patch.object(
                composer, "confirm_template_replace", return_value=True
            ) as confirm:
                controller._apply(composer, template.id)
                confirm.assert_called_once()
            self.assertEqual(
                composer.current_draft(draft),
                replace(draft, subject=template.subject, body=template.body),
            )
            composer.body_field.setPlainText("Edited draft")
            self.assertEqual(service.list_templates().result(5), saved)
            composer.close()
