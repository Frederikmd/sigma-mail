import os
import unittest
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication

from sigma_mail.composer import ComposerWindow
from sigma_mail.inbox_cache import InboxCache
from sigma_mail.inbox_service import InboxService
from sigma_mail.local_draft_controller import LocalDraftController
from sigma_mail.models import Draft, FieldError, MailTemplate, SendResult, Submission
from sigma_mail.template_controller import TemplateController
from sigma_mail.validation import validate_submission


class ComposerAndStorageChecks(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "mail.sqlite3"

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
                service.send_draft.assert_called_once_with(draft, None)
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
