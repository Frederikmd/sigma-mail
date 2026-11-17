import os
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from PyQt6.QtCore import QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

from sigma_mail.composer import ComposerWindow
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import MailTemplate, StorageFailure
from sigma_mail.template_dialogs import TemplateEditorDialog, TemplateManagerDialog
from sigma_mail.widgets import MailboxWindow


class EmailTemplateChecks(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(self.app.processEvents)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mail.sqlite3"

    def test_manage_and_save_from_composer_persist_across_reopen(self) -> None:
        def manage(dialog: TemplateManagerDialog) -> int:
            self._save_in_dialog(
                dialog.new_button.click, "Meeting note", "Meeting", "Meet on Tuesday."
            )
            self.assertEqual(dialog.templates.currentItem().text(), "Meeting note")
            self._save_in_dialog(
                dialog.edit_button.click,
                "Friday meeting",
                "Updated meeting",
                "Meet on Friday.",
                "Lee <lee@EXAMPLE.org>",
                before=("Meeting note", "Meeting", "Meet on Tuesday.", ""),
            )
            self._save_in_dialog(dialog.new_button.click, "Delete me", "", "")
            dialog.templates.setCurrentRow(0)
            self.assertEqual(dialog.templates.currentItem().text(), "Delete me")
            with patch.object(dialog, "confirm_delete", return_value=True):
                dialog.delete_button.click()
            self._wait_for(lambda: dialog.status.text() == "Template deleted.")
            return QDialog.DialogCode.Rejected

        with self._mailbox() as (service, window):
            with patch.object(TemplateManagerDialog, "exec", new=manage):
                window.manage_templates_action.trigger()
            composer = self._new_composer(window)
            composer.to_field.setText("lee@example.org")
            composer.set_content("Reminder", "Bring notes.\n")
            with patch.object(service, "send_draft") as send:
                self._save_in_dialog(
                    composer.save_template_button.click,
                    "Bring notes",
                    "Reminder",
                    "Bring notes.\n",
                    before=("", "Reminder", "Bring notes.\n", ""),
                )
                send.assert_not_called()
            self.assertEqual(
                composer.save_status.text(), "Template saved on this device."
            )
            self.assertEqual(
                self._fields(composer),
                ("lee@example.org", "", "", "Reminder", "Bring notes.\n"),
            )
            snapshot = service.snapshot().result(5)
            self.assertFalse(snapshot.sent)
            self.assertFalse(snapshot.drafts)

        expected = (
            ("Bring notes", "Reminder", "Bring notes.\n", ()),
            (
                "Friday meeting",
                "Updated meeting",
                "Meet on Friday.",
                ("lee@example.org",),
            ),
        )
        with self._mailbox() as (service, window):
            reopened = service.list_templates().result(5)
            self.assertEqual(
                tuple(
                    (item.name, item.subject, item.body, item.recipients)
                    for item in reopened
                ),
                expected,
            )
            composer = self._new_composer(window)
            self._wait_for(lambda: composer.templates.count() == 2)
            self.assertEqual(composer.templates.itemText(1), "Friday meeting")

    def test_use_cancels_or_replaces_only_content_and_edits_are_independent(
        self,
    ) -> None:
        template = MailTemplate("review", "Review note", "Review", "Please review.")
        with closing(self._service()) as service:
            self._save_template(service, template)
        with self._mailbox() as (service, window):
            composer = self._new_composer(window)
            self._wait_for(composer.apply_button.isEnabled)
            with patch.object(composer, "confirm_template_replace") as prompt:
                composer.apply_button.click()
                prompt.assert_not_called()
            self.assertEqual(
                self._fields(composer), ("", "", "", "Review", "Please review.")
            )

            original = (
                "ana@example.org",
                "pat@example.org",
                "jo@example.org",
                "My draft",
                "Keep my text.",
            )
            for field, value in zip(
                (composer.to_field, composer.cc_field, composer.bcc_field), original[:3]
            ):
                field.setText(value)
            composer.set_content(*original[3:])
            self._answer_replacement(composer.apply_button.click, "Cancel")
            self.assertEqual(self._fields(composer), original)
            self._answer_replacement(composer.apply_button.click, "Replace")
            self.assertEqual(
                self._fields(composer), (*original[:3], "Review", "Please review.")
            )

            composer.set_content("Edited copy", "Changed draft only.")
            composer.save_button.click()
            self._wait_for(
                lambda: composer.save_status.text() == "Draft saved on this device."
            )
            self.assertEqual(service.list_templates().result(5), (template,))

    def test_recipient_suggestions_are_exact_sorted_and_require_explicit_use(
        self,
    ) -> None:
        with closing(self._service()) as service:
            for name in ("Review note", "Agenda"):
                self._save_template(
                    service,
                    MailTemplate(name, name, name, "Please review."),
                    "lee@example.org",
                )
            self._save_template(
                service,
                MailTemplate("other", "Other", "Other", "Other body"),
                "slee@example.org",
            )

        with self._mailbox() as (_, window):
            composer = self._new_composer(window)
            self._wait_for(lambda: composer.templates.count() == 3)
            composer.set_content("My draft", "Keep my text.")
            composer.to_field.setText("Lee@example.org")
            self.assertFalse(composer.suggestion_panel.isVisible())
            composer.to_field.setText("lee@example.org.invalid")
            self.assertFalse(composer.suggestion_panel.isVisible())
            composer.to_field.setText("Unfinished <")
            composer.cc_field.setText(
                "Review contact <lee@EXAMPLE.ORG>, ana@example.org"
            )
            self.assertTrue(composer.suggestion_panel.isVisible())
            self.assertEqual(
                [
                    composer.suggestions.itemText(i)
                    for i in range(composer.suggestions.count())
                ],
                ["Agenda", "Review note"],
            )
            composer.cc_field.clear()
            self.assertFalse(composer.suggestion_panel.isVisible())
            composer.bcc_field.setText("lee@example.org")
            original = self._fields(composer)
            self.assertEqual(original[3:], ("My draft", "Keep my text."))
            composer.suggestions.setCurrentIndex(1)
            self.assertEqual(self._fields(composer), original)
            with patch.object(
                composer, "confirm_template_replace", return_value=True
            ) as prompt:
                composer.use_suggestion_button.click()
                prompt.assert_called_once_with()
            self.assertEqual(
                self._fields(composer), (*original[:3], "Review note", "Please review.")
            )

    def test_conflicting_name_and_invalid_association_preserve_saved_template(
        self,
    ) -> None:
        with closing(self._service()) as service:
            template = MailTemplate("review", "Review", "Review", "Please review.")
            self._save_template(service, template)
            conflict = service.save_template(
                MailTemplate("second", " review ", "Other", "Other body"),
                "",
                create=True,
            ).result(5)
            self.assertIsInstance(conflict, StorageFailure)
            self.assertIn("already exists", conflict.reason)
            invalid = service.save_template(
                template, "unfinished@", create=False
            ).result(5)
            self.assertIsInstance(invalid, StorageFailure)
            self.assertIn("recipient addresses", invalid.reason)
            self.assertEqual(service.list_templates().result(5), (template,))

    def _save_template(
        self, service: InboxService, template: MailTemplate, addresses: str = ""
    ) -> None:
        result = service.save_template(template, addresses, create=True).result(5)
        self.assertIsInstance(result, MailTemplate)

    def _answer_replacement(self, action, choice: str) -> None:
        answered = False

        def answer() -> None:
            nonlocal answered
            dialog = self.app.activeModalWidget()
            if isinstance(dialog, QMessageBox):
                for button in dialog.buttons():
                    if button.text().replace("&", "") == choice:
                        answered = dialog.windowTitle() == "Replace subject and body?"
                        button.click()
                        return
            if isinstance(dialog, QDialog):
                dialog.reject()

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(answer)
        timer.start(0)
        try:
            action()
        finally:
            timer.stop()
        self.assertTrue(answered)

    def _save_in_dialog(
        self, action, name, subject, body, addresses="", *, before=None
    ) -> None:
        def edit(dialog: TemplateEditorDialog) -> int:
            if before is not None:
                self.assertEqual(
                    (
                        dialog.name_field.text(),
                        dialog.subject_field.text(),
                        dialog.body_field.toPlainText(),
                        dialog.address_field.text(),
                    ),
                    before,
                )
            dialog.name_field.setText(name)
            dialog.subject_field.setText(subject)
            dialog.body_field.setPlainText(body)
            dialog.address_field.setText(addresses)
            dialog.save_button.click()
            self._wait_for(lambda: dialog.result() == QDialog.DialogCode.Accepted)
            return dialog.result()

        # Keep the actual widgets and queued save handler in the loop.
        with patch.object(TemplateEditorDialog, "exec", new=edit):
            action()

    @contextmanager
    def _mailbox(self):
        with closing(self._service()) as service:
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller.start()
            window.show()
            try:
                self._wait_for(window.new_action.isEnabled)
                yield service, window
            finally:
                with patch.object(
                    ComposerWindow,
                    "ask_close_choice",
                    return_value=QMessageBox.StandardButton.Discard,
                ):
                    window.close()
                window.deleteLater()
                self.app.processEvents()

    def _service(self) -> InboxService:
        def fail_if_connected():
            self.fail("Templates must be usable without Gmail.")

        return InboxService(self.path, connect=fail_if_connected)

    def _new_composer(self, window: MailboxWindow) -> ComposerWindow:
        window.new_action.trigger()
        return next(
            widget
            for widget in window.findChildren(ComposerWindow)
            if widget.isVisible()
        )

    @staticmethod
    def _fields(composer: ComposerWindow) -> tuple[str, ...]:
        return (
            composer.to_field.text(),
            composer.cc_field.text(),
            composer.bcc_field.text(),
            composer.subject_field.text(),
            composer.body_field.toPlainText(),
        )

    def _wait_for(self, condition) -> None:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if condition():
                return
            QTest.qWait(10)
        self.fail("The template UI did not reach the expected state.")
