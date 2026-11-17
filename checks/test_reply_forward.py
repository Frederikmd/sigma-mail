"""Exercise Reply and Forward using a local Inbox cache."""

import os
import time
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from sigma_mail.composer import ComposerWindow
from sigma_mail.composer_controller import prepare_draft
from sigma_mail.gmail_imap import decode_message
from sigma_mail.gmail_smtp import prepare_message
from sigma_mail.inbox_cache import InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import AvailableContent
from sigma_mail.validation import validate_submission
from sigma_mail.widgets import MailboxWindow


def source_message():
    raw = (
        b"From: Sender <sender@example.org>\r\n"
        b"Reply-To: Feedback <feedback@example.org>\r\n"
        b"To: owner@example.org\r\n"
        b"Cc: cc@example.org\r\n"
        b"Bcc: hidden@example.org\r\n"
        b"Message-ID: <parent@example.org>\r\n"
        b"References: <earlier@example.org>\r\n"
        b"Subject: RE: Re: Prototype review\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"First line.\r\nSecond line."
    )
    return decode_message("42:7", raw, datetime.now(timezone.utc), False, False)


class ReplyForwardTest(unittest.TestCase):
    def test_reply_to_fallback_single_prefix_and_thread_references(self) -> None:
        source = source_message()
        content = AvailableContent(source.summary, source.body)
        reply = prepare_draft("owner@example.org", "reply", content)
        self.assertEqual(reply.to, "Feedback <feedback@example.org>")
        self.assertEqual((reply.cc, reply.bcc), ("", ""))
        self.assertEqual(reply.subject, "Re: Prototype review")
        self.assertTrue(reply.body.startswith("\n\n"))
        self.assertIn("> First line.\n> Second line.", reply.body)
        self.assertEqual(
            reply.references, ("<earlier@example.org>", "<parent@example.org>")
        )
        recipients = validate_submission(reply)
        addresses, wire = prepare_message("owner@example.org", reply, recipients)
        self.assertEqual(addresses, ("feedback@example.org",))
        self.assertIn(b"References: <earlier@example.org> <parent@example.org>", wire)
        self.assertNotIn(b"hidden@example.org", wire)

        old_headers = replace(source.summary, reply_to=None, internet_message_id=None)
        fallback = prepare_draft(
            "owner@example.org", "reply", AvailableContent(old_headers, source.body)
        )
        self.assertEqual(fallback.to, "Sender <sender@example.org>")

    def test_forward_quoted_block_excludes_bcc_and_clears_destinations(self) -> None:
        source = source_message()
        headers = replace(source.summary, subject="fw: Fwd: Prototype review")
        forward = prepare_draft(
            "owner@example.org", "forward", AvailableContent(headers, source.body)
        )
        self.assertEqual((forward.to, forward.cc, forward.bcc), ("", "", ""))
        self.assertEqual(forward.subject, "Fwd: Prototype review")
        self.assertIn("Forwarded message:\nFrom: Sender", forward.body)
        self.assertIn("To: owner@example.org", forward.body)
        self.assertIn("CC: cc@example.org", forward.body)
        self.assertIn(source.body, forward.body)
        self.assertNotIn("hidden@example.org", forward.body)

    def test_cached_actions_open_editors_and_preserve_local_reply_draft(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        self.addCleanup(app.processEvents)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "mail.sqlite3"
        source = source_message()
        missing = replace(
            source,
            summary=replace(source.summary, id="42:8"),
            body=None,
            missing_reason="Inbox body unavailable.",
        )
        with closing(InboxCache(path)) as cache:
            cache.begin_scan("owner@example.org")
            cache.commit_batch(42, [(7, source), (8, missing)])

        def no_connection():
            self.fail("Opening a cached message must not start IMAP")

        service = InboxService(path, connect=no_connection)
        self.addCleanup(service.close)
        window = MailboxWindow(demo=False)
        self.addCleanup(window.deleteLater)
        controller = InboxController(service, window)
        controller.start()
        window.show()
        self._wait_for(window.new_action.isEnabled)
        window.select_message("42:8")
        self._wait_for(
            lambda: "need the full cached body" in window.content_state.text()
        )
        self.assertFalse(window.reply_action.isEnabled())
        self.assertFalse(window.forward_action.isEnabled())
        window.select_message("42:7")
        self._wait_for(window.reply_action.isEnabled)
        self.assertTrue(window.forward_action.isEnabled())

        with patch("sigma_mail.inbox_service.gmail_session") as smtp:
            window.forward_action.trigger()
            editor = next(
                e for e in window.findChildren(ComposerWindow) if e.isVisible()
            )
            self.assertEqual(editor.to_field.text(), "")
            self.assertIn("Forwarded message:", editor.body_field.toPlainText())
            with patch.object(
                editor,
                "ask_close_choice",
                return_value=QMessageBox.StandardButton.Discard,
            ):
                self.assertTrue(editor.close())
            window.reply_action.trigger()
            editor = next(
                e for e in window.findChildren(ComposerWindow) if e.isVisible()
            )
            self.assertEqual(editor.to_field.text(), "Feedback <feedback@example.org>")
            editor.body_field.insertPlainText("My reply")
            editor.save_button.click()
            self._wait_for(
                lambda: editor.save_status.text() == "Draft saved on this device."
            )
            self.assertTrue(editor.close())
            window.select_folder("drafts")
            self._wait_for(lambda: window.messages.topLevelItemCount() == 1)
            window.messages.setCurrentItem(window.messages.topLevelItem(0))
            self._wait_for(window.edit_draft_action.isEnabled)
            window.edit_draft_action.trigger()
            editor = next(
                e for e in window.findChildren(ComposerWindow) if e.isVisible()
            )
            self.assertTrue(editor.body_field.toPlainText().startswith("My reply"))
            self.assertIn("> First line.", editor.body_field.toPlainText())
            self.assertEqual(editor.to_field.text(), "Feedback <feedback@example.org>")
            smtp.assert_not_called()
            self.assertTrue(window.close())

    def _wait_for(self, condition) -> None:
        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for cached mailbox UI.")
            QTest.qWait(10)
