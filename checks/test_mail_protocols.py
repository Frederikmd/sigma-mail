import smtplib
import unittest
from threading import Event
from unittest.mock import Mock, call

from sigma_mail.action_trace import ActionTrace, current_action
from sigma_mail.gmail_imap import (
    GmailInbox, InboxScan, MailboxOutcomeUnknown, MoveVerification, RefreshError,
)
from sigma_mail.gmail_smtp import submit
from sigma_mail.inbox_cache import PENDING_BODY
from sigma_mail.models import GmailReadState


class MailProtocolChecks(unittest.TestCase):
    def test_header_preview_returns_a_selectable_message_with_body_pending(self):
        raw = b"Subject: Preview subject\r\nFrom: sender@example.org\r\n\r\n"
        prefix = (
            f'1 (UID 1 FLAGS () X-GM-MSGID 1001 RFC822.SIZE 500 '
            f'INTERNALDATE "01-Jan-2026 00:00:00 +0000" BODY[HEADER]<0> {{{len(raw)}}}'
        ).encode()
        inbox = GmailInbox()
        inbox._session = Mock()
        inbox._session.uid.return_value = ("OK", [(prefix, raw), b")"])

        ((uid, preview),) = inbox.preview_headers(InboxScan(1, (1,)), (1,))

        self.assertEqual((uid, preview.summary.subject), (1, "Preview subject"))
        self.assertIsNone(preview.body)
        self.assertEqual(preview.missing_reason, PENDING_BODY)
        self.assertIn("BODY.PEEK[HEADER]<0.32768>", inbox._session.uid.call_args.args[2])

    def test_batch_fetch_matches_each_body_to_its_uid(self):
        first = b"Subject: First\r\n\r\nFirst body"
        second = b"Subject: Second\r\n\r\nSecond body"
        response = [
            (
                f'4 (FLAGS (\\Seen) BODY[]<0> {{{len(second)}}}'.encode(), second,
            ),
            f' UID 22 X-GM-MSGID 222 RFC822.SIZE {len(second)} INTERNALDATE "01-Jan-2026 00:00:00 +0000")'.encode(),
            rb"13 (FLAGS (\Seen) UID 303)",
            (
                f'3 (UID 11 FLAGS () X-GM-MSGID 111 RFC822.SIZE {len(first)} '
                f'INTERNALDATE "01-Jan-2026 00:00:00 +0000" BODY[]<0> {{{len(first)}}}'.encode(),
                first,
            ),
            b")",
        ]
        inbox = GmailInbox()
        inbox._session = Mock()
        inbox._session.uid.return_value = ("OK", response)
        scan = InboxScan(42, (11, 22), "gmail:Project")

        (batch,) = list(inbox.batches(scan, Event()))
        self.assertEqual([(uid, mail.body) for uid, mail in batch], [
            (11, "First body"), (22, "Second body"),
        ])
        self.assertEqual([mail.summary.id for _, mail in batch], ["gmail:Project:42:11", "gmail:Project:42:22"])
        self.assertEqual([mail.summary.gmail_message_id for _, mail in batch], ["111", "222"])
        self.assertFalse(batch[0][1].summary.is_read)
        self.assertTrue(batch[1][1].summary.is_read)
        inbox._session.uid.assert_called_once()
        operation, ids, fields = inbox._session.uid.call_args.args
        self.assertEqual((operation, ids), ("FETCH", "11,22"))
        self.assertIn("BODY.PEEK[]<0.2097152>", fields)

        with self.assertRaisesRegex(RefreshError, "unexpected message identifier"):
            list(inbox.batches(InboxScan(42, (11, 23)), Event()))

    def test_smtp_accepted_rejected_and_uncertain(self):
        cases = (
            ((250, b"accepted"), "accepted"),
            ((554, b"rejected"), "failed"),
            (smtplib.SMTPServerDisconnected(), "uncertain"),
        )
        for reply, expected in cases:
            with self.subTest(outcome=expected):
                smtp = Mock()
                smtp.mail.return_value = (250, b"ok")
                smtp.rcpt.return_value = (250, b"ok")
                smtp.docmd.return_value = (354, b"send data")
                smtp.getreply.side_effect = [reply]

                result = submit(smtp, "a@example.org", ("b@example.org",), b"data")

                self.assertEqual(result.state, expected)
                smtp.send.assert_called_once_with(b"data")

    def test_read_flag_is_verified_in_the_selected_folder(self):
        for reply_contains_flags in (True, False):
            with self.subTest(reply_contains_flags=reply_contains_flags):
                session = Mock()
                session.select.return_value = ("OK", [])
                session.response.return_value = ("UIDVALIDITY", [b"42"])
                session.uid.side_effect = [
                    ("OK", [rb"7 (UID 7 FLAGS (\Seen))"] if reply_contains_flags else []),
                    ("OK", [rb"7 (UID 7 FLAGS (\Seen) X-GM-MSGID 101)"]),
                ]
                inbox = GmailInbox()
                inbox._session = session

                result = inbox.set_read(
                    "gmail:Review Notes", 42, (7,), True, known_states={7: GmailReadState("101", False)},
                )

                self.assertEqual(result, {7: GmailReadState("101", True)})
                session.select.assert_called_once_with('"Review Notes"', readonly=False)
                calls = [call("STORE", "7", "+FLAGS", r"(\Seen)")]
                if not reply_contains_flags:
                    calls.append(call("FETCH", "7", "(UID FLAGS X-GM-MSGID)"))
                self.assertEqual(session.uid.call_args_list, calls)

    def test_move_verifies_gmail_id_and_destination_uid_before_reporting_success(self):
        cases = (("OK", None, b"101"), ("OK", b"42 5 8:9", b"999"), ("NO", b"42 5 8", b"999"))
        for move_status, copy_uid, destination_identity in cases:
            with self.subTest(status=move_status, copy_uid=copy_uid):
                inbox = GmailInbox()
                session = inbox._session = Mock()
                session.capabilities = ()
                session.capability.return_value = ("OK", [b"IMAP4rev1 MOVE"])
                session.select.return_value = ("OK", [])
                responses = {
                    "CAPABILITY": [[None]], "UIDVALIDITY": [[b"10"], [b"42"]],
                    "COPYUID": [[None], [copy_uid]], "EXISTS": [[None]],
                }
                session.response.side_effect = lambda name: (name, responses[name].pop(0))
                source_check = [("OK", [b""])] if move_status == "NO" else []
                session.uid.side_effect = [
                    ("OK", [b"1 (UID 5 FLAGS () X-GM-MSGID 101)"]),
                    (move_status, []),
                    *source_check,
                    ("OK", [b"8"]),
                    ("OK", [rb"1 (UID 8 FLAGS (\Seen) X-GM-MSGID " + destination_identity + b")"]),
                ]

                if destination_identity == b"101":
                    result = inbox.move("inbox", "gmail:test", 10, (5,))
                    self.assertEqual(result, MoveVerification(
                        {5: "moved"}, 42, {5: (8, GmailReadState("101", True))},
                    ))
                else:
                    with self.assertRaises(MailboxOutcomeUnknown):
                        inbox.move("inbox", "gmail:test", 10, (5,))
                move_calls = [entry for entry in session.uid.call_args_list if entry.args[0] == "MOVE"]
                self.assertEqual(move_calls, [call("MOVE", "5", '"test"')])
                self.assertEqual(session.select.call_args_list, [
                    call("INBOX", readonly=False), call('"test"', readonly=True),
                ])

    def test_move_without_copy_uid_verifies_destination_in_one_metadata_fetch(self):
        inbox = GmailInbox()
        session = inbox._session = Mock()
        session.capabilities = ()
        session.select.return_value = ("OK", [])
        session.response.side_effect = [
            ("CAPABILITY", [b"IMAP4rev1 MOVE"]), ("UIDVALIDITY", [b"10"]),
            ("COPYUID", [None]), ("COPYUID", [None]),
            ("UIDVALIDITY", [b"42"]), ("EXISTS", [b"3000"]),
        ]
        session.uid.return_value = ("OK", [])
        session.fetch.return_value = ("OK", [rb"3000 (UID 4000 FLAGS (\Seen) X-GM-MSGID 101)"])

        token = current_action.set(ActionTrace("move"))
        try:
            with self.assertLogs("sigma_mail.action_trace", level="INFO") as logged:
                result = inbox.move("inbox", "gmail:test", 10, (5,), known_states={5: GmailReadState("101", False)})
        finally:
            current_action.reset(token)

        self.assertEqual(result, MoveVerification({5: "moved"}, 42, {5: (4000, GmailReadState("101", True))}))
        log = "\n".join(logged.output)
        self.assertIn("stage=imap_start", log)
        self.assertIn("command=UID MOVE status=OK", log)
        self.assertIn("command=FETCH destination flags status=OK", log)
        self.assertNotIn("gmail:test", log)
        session.capability.assert_not_called()
        session.uid.assert_called_once_with("MOVE", "5", '"test"')
        session.fetch.assert_called_once_with("2937:3000", "(UID FLAGS X-GM-MSGID)")

    def test_move_uses_complete_copy_uid_response_without_extra_gmail_requests(self):
        inbox = GmailInbox()
        session = inbox._session = Mock()
        session.capabilities = ("IMAP4REV1", "MOVE", "UIDPLUS")
        session.select.return_value = ("OK", [])
        session.response.side_effect = [
            ("UIDVALIDITY", [b"10"]), ("COPYUID", [None]), ("COPYUID", [b"42 5:6 8,14"]),
        ]
        session.uid.side_effect = [
            ("OK", [rb"1 (UID 5 FLAGS (\Seen) X-GM-MSGID 101)", b"2 (UID 6 FLAGS () X-GM-MSGID 102)"]),
            ("OK", []),
        ]

        result = inbox.move("inbox", "gmail:test", 10, (5, 6))

        self.assertEqual(result, MoveVerification(
            {5: "moved", 6: "moved"}, 42,
            {5: (8, GmailReadState("101", True)), 6: (14, GmailReadState("102", False))},
        ))
        session.capability.assert_not_called()
        session.select.assert_called_once_with("INBOX", readonly=False)
        self.assertEqual(session.uid.call_args_list, [
            call("FETCH", "5,6", "(UID FLAGS X-GM-MSGID)"),
            call("MOVE", "5,6", '"test"'),
        ])
