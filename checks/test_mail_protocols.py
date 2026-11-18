import smtplib
import unittest
from unittest.mock import Mock, call

from sigma_mail.gmail_imap import GmailInbox
from sigma_mail.gmail_smtp import submit
from sigma_mail.models import GmailReadState


class MailProtocolChecks(unittest.TestCase):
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
        session = Mock()
        session.select.return_value = ("OK", [])
        session.response.return_value = ("UIDVALIDITY", [b"42"])
        session.uid.side_effect = [
            ("OK", [b"7 (UID 7 FLAGS () X-GM-MSGID 101)"]),
            ("OK", []),
            ("OK", [rb"7 (UID 7 FLAGS (\Seen) X-GM-MSGID 101)"]),
        ]
        inbox = GmailInbox()
        inbox._session = session

        result = inbox.set_read("gmail:Review Notes", 42, (7,), True)

        self.assertEqual(result, {7: GmailReadState("101", True)})
        self.assertEqual(
            session.select.call_args_list,
            [
                call('"Review Notes"', readonly=False),
                call('"Review Notes"', readonly=True),
            ],
        )
        session.uid.assert_any_call("STORE", "7", "+FLAGS.SILENT", r"(\Seen)")
