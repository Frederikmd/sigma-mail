"""Local checks for SMTP submission safety and the two-account workflow."""

import smtplib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication, QWidget

from sigma_mail.composer import ComposerWindow
from sigma_mail.gmail_imap import Access, InboxScan, decode_message
from sigma_mail.gmail_smtp import submit
from sigma_mail.inbox_cache import InboxCache
from sigma_mail.inbox_service import InboxService
from sigma_mail.local_draft_controller import LocalDraftController
from sigma_mail.models import Draft, FieldError


class SendingTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mail.sqlite3"
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan("account-a@example.org")
        self.service = InboxService(self.path)
        self.addCleanup(self.service.close)
        credentials = patch.object(
            self.service, "_password_for", return_value="fixture"
        )
        credentials.start()
        self.addCleanup(credentials.stop)
        imap = patch("sigma_mail.gmail_imap.imaplib.IMAP4_SSL")
        self.imap = imap.start()
        self.imap.return_value.list.return_value = ("OK", [])
        self.addCleanup(imap.stop)
        self.draft = Draft(
            "draft-test",
            "",
            to="Account B <account-b@example.org>",
            cc="cc@example.org",
            bcc="private@example.org",
            subject="TP-03 Round trip fixture",
            body="Outbound fixture\n.line",
        )

    def _server(self) -> Mock:
        server = Mock()
        server.mail.return_value = (250, b"ok")
        server.rcpt.return_value = (250, b"ok")
        server.docmd.return_value = (354, b"go")
        server.getreply.return_value = (250, b"queued")
        return server

    def test_tp01_invalid_recipient_keeps_composer_fields(self) -> None:
        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        editor = ComposerWindow(parent, demo=False)
        controller = LocalDraftController(
            self.service, editor, Draft("invalid", ""), saved=False
        )
        editor.show()
        editor.to_field.setText("james.com")
        editor.subject_field.setText("TP-01 Draft")
        editor.body_field.setPlainText("Keep this text.")
        expected = editor.current_draft(Draft("invalid", ""))
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            with patch.object(
                self.service, "send_draft", wraps=self.service.send_draft
            ) as send:
                editor.send_button.click()
                send.assert_not_called()
            self.assertIsInstance(
                self.service.send_draft(expected, None).result(timeout=5), FieldError
            )
            session.assert_not_called()
        self.assertEqual(editor.current_draft(Draft("invalid", "")), expected)
        self.assertTrue(editor.field_errors["to"].isVisible())
        self.assertTrue(editor.isVisible())
        self.assertEqual(self.service.snapshot().result(timeout=5).sent, ())
        editor.hide()
        parent.deleteLater()
        app.processEvents()
        self.assertIsNotNone(controller)

    def test_accepted_sends_once_and_bcc_is_envelope_only(self) -> None:
        server = self._server()
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            session.return_value.__enter__.return_value = server
            first = self.service.send_draft(self.draft, None)
            second = self.service.send_draft(self.draft, None)
            self.assertEqual(first.result(timeout=5).submission.state, "accepted")
            self.assertTrue(second.result(timeout=5).blocked)
            session.assert_called_once_with("account-a@example.org", "fixture")
        server.send.assert_called_once()
        self.assertEqual(
            [call.args[0] for call in server.rcpt.call_args_list],
            ["account-b@example.org", "cc@example.org", "private@example.org"],
        )
        wire = server.send.call_args.args[0]
        self.assertNotIn(b"private@example.org", wire)
        self.assertIn(b"\r\n..line\r\n.\r\n", wire)
        snapshot = self.service.snapshot().result(timeout=5)
        self.assertEqual(snapshot.drafts, ())
        self.assertEqual([item.id for item in snapshot.sent], [self.draft.id])
        self.assertEqual(snapshot.sent[0].sender, "account-a@example.org")

        reply = (
            b"From: account-b@example.org\r\n"
            b"To: account-a@example.org\r\n"
            b"Subject: Re: TP-03 Round trip fixture\r\n\r\nReply fixture"
        )
        inbox = Mock()
        inbox.__enter__ = Mock(return_value=inbox)
        inbox.__exit__ = Mock(return_value=False)
        inbox.scan.return_value = InboxScan(5, (1,))
        inbox.list_folders.return_value = ()
        received = decode_message(
            "5:1", reply, datetime.now(timezone.utc), False, False
        )
        inbox.batches.return_value = [[(1, received)]]
        with patch.object(self.service, "_connect", return_value=inbox):
            for _ in range(2):
                result = self.service.refresh(
                    Access("account-a@example.org", "fixture"), lambda _: None
                ).result(timeout=5)
                self.assertTrue(result.online, result.message)
                self.assertTrue(result.message.startswith("Inbox refreshed."), result)
        snapshot = self.service.snapshot().result(timeout=5)
        self.assertEqual([item.id for item in snapshot.messages], ["5:1"])
        self.assertEqual(snapshot.messages[0].sender, "account-b@example.org")
        self.assertEqual(
            self.service.read_body("5:1").result(timeout=5).text, "Reply fixture"
        )

    def test_partial_recipient_refusal_stops_before_data(self) -> None:
        server = self._server()
        server.rcpt.side_effect = [(250, b"ok"), (550, b"rejected")]
        result = submit(
            server,
            "account-a@example.org",
            ("b@example.org", "c@example.org"),
            b"fixture",
        )
        self.assertEqual(result.state, "failed")
        server.docmd.assert_not_called()
        server.send.assert_not_called()

    def test_definite_rejection_keeps_the_saved_draft_available(self) -> None:
        server = self._server()
        server.getreply.return_value = (554, b"rejected")
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            session.return_value.__enter__.return_value = server
            rejected = self.service.send_draft(self.draft, None).result(timeout=5)
            self.assertEqual(rejected.submission.state, "failed")
            self.assertFalse(rejected.blocked)
            snapshot = self.service.snapshot().result(timeout=5)
            self.assertEqual(snapshot.sent, ())
            self.assertFalse(snapshot.drafts[0].submission_locked)
            saved = self.service.read_draft(self.draft.id).result(timeout=5)
            self.assertEqual(saved.body, self.draft.body)
            server.getreply.return_value = (250, b"queued")
            retried = self.service.send_draft(saved, saved).result(timeout=5)
            self.assertEqual(retried.submission.state, "accepted")
            self.assertEqual(session.call_count, 2)

    def test_lost_final_reply_keeps_draft_locked_after_reopen(self) -> None:
        server = self._server()
        server.getreply.side_effect = smtplib.SMTPServerDisconnected()
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            session.return_value.__enter__.return_value = server
            result = self.service.send_draft(self.draft, None).result(timeout=5)
            self.assertEqual(result.submission.state, "uncertain")
            with closing(InboxService(self.path)) as reopened:
                snapshot = reopened.snapshot().result(timeout=5)
                self.assertTrue(snapshot.drafts[0].submission_locked)
                self.assertTrue(
                    reopened.send_draft(self.draft, self.draft)
                    .result(timeout=5)
                    .blocked
                )
            session.assert_called_once()
            self.imap.assert_not_called()
        self.assertEqual(
            self.service.read_draft(self.draft.id).result(timeout=5),
            replace(self.draft, sender="account-a@example.org"),
        )

    def test_failed_outcome_write_keeps_acceptance_and_pending_guard(self) -> None:
        server = self._server()
        with (
            patch("sigma_mail.inbox_service.gmail_session") as session,
            patch.object(
                InboxCache, "record_submission", side_effect=sqlite3.OperationalError
            ),
        ):
            session.return_value.__enter__.return_value = server
            result = self.service.send_draft(self.draft, None).result(timeout=5)
            self.assertEqual(result.submission.state, "accepted")
            self.assertIn("Could not record", result.error)
            with closing(InboxCache(self.path)) as reopened:
                self.assertTrue(reopened.snapshot().drafts[0].submission_locked)
            self.assertTrue(
                self.service.send_draft(self.draft, self.draft)
                .result(timeout=5)
                .blocked
            )
            session.assert_called_once()
            self.imap.assert_not_called()

    def test_accepted_sent_reconciles_by_exact_message_id_after_restart(self) -> None:
        smtp = self._server()
        imap = self.imap.return_value
        mail_folder = '"[GoogleMail]/Gesendet"'
        imap.list.return_value = (
            "OK",
            [rb'(\HasNoChildren \sEnT) "/" ' + mail_folder.encode()],
        )
        imap.select.return_value = ("OK", [])
        imap.response.return_value = ("UIDVALIDITY", [b"5"])
        exact_visible = False

        def sent_message_id():
            message = BytesParser(policy=policy.default).parsebytes(
                smtp.send.call_args.args[0][:-3]
            )
            return str(message["Message-ID"])

        def uid(command, *args):
            if command == "SEARCH" and args[1:] == ("ALL",):
                return "OK", [b""]
            if command == "SEARCH":
                self.assertEqual(
                    args, (None, "HEADER", "Message-ID", f'"{sent_message_id()}"')
                )
                return "OK", [b"1 2" if exact_visible else b"1"]
            self.assertEqual(command, "FETCH")
            uid_value = int(args[0])
            header = (
                sent_message_id()
                if uid_value == 2
                else f"<prefix-{sent_message_id()[1:]}"
            )
            body = f"Message-ID: {header}\r\n\r\nSent fixture".encode()
            metadata = (
                f"{uid_value} (UID {uid_value} FLAGS (\\Seen) X-GM-MSGID {100 + uid_value} "
                f'INTERNALDATE "01-Nov-2026 12:00:00 +0000" RFC822.SIZE {len(body)}'
            ).encode()
            return "OK", [(metadata, body), b")"]

        imap.uid.side_effect = uid
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            session.return_value.__enter__.return_value = smtp
            accepted = self.service.send_draft(self.draft, None).result(5)
            self.assertEqual(accepted.submission.state, "accepted")
            self.assertIn("not yet confirmed", accepted.sent_status)
            self.assertIsNone(
                self.service.snapshot().result(5).sent[0].gmail_message_id
            )
            exact_visible = True
            with closing(InboxService(self.path)) as restarted:
                refreshed = restarted.refresh(
                    Access("account-a@example.org", "fixture"), lambda _: None
                ).result(5)
                self.assertIn("Gmail Sent: 1 confirmed, 0 awaiting", refreshed.message)
                sent = restarted.snapshot().result(5).sent
                self.assertEqual(
                    [(item.id, item.gmail_message_id) for item in sent],
                    [(self.draft.id, "102")],
                )
            session.assert_called_once()
        imap.select.assert_any_call(mail_folder, readonly=True)
        smtp.send.assert_called_once()

    def test_sent_connection_failure_keeps_smtp_acceptance(self) -> None:
        server = self._server()
        self.imap.side_effect = OSError("fixture disconnected")
        with patch("sigma_mail.inbox_service.gmail_session") as session:
            session.return_value.__enter__.return_value = server
            result = self.service.send_draft(self.draft, None).result(5)
            self.assertEqual(result.submission.state, "accepted")
            self.assertIn("not yet confirmed", result.sent_status)
            self.assertTrue(result.blocked)
            server.send.assert_called_once()
        snapshot = self.service.snapshot().result(5)
        self.assertEqual(snapshot.drafts, ())
        self.assertEqual([item.id for item in snapshot.sent], [self.draft.id])
