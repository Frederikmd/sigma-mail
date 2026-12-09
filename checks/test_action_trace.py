import imaplib
import unittest
from unittest.mock import patch

from sigma_mail.action_trace import (
    ActionTrace, TimedIMAP4SSL, current_action, imap_call,
)


class ActionTraceChecks(unittest.TestCase):
    def test_transport_trace_preserves_io_and_excludes_contents(self):
        # Exercise the real transport overrides without opening a network socket.
        session = object.__new__(TimedIMAP4SSL)
        secret = b"synthetic-private-content"
        with patch.object(imaplib.IMAP4_SSL, "send") as send, patch.object(
            imaplib.IMAP4_SSL, "readline", return_value=secret
        ) as read:
            def command():
                session.send(secret)
                self.assertEqual(session.readline(), secret)
                return "OK", [secret]

            token = current_action.set(ActionTrace("move"))
            try:
                with self.assertLogs("sigma_mail.action_trace", level="INFO") as logs:
                    self.assertEqual(imap_call("SELECT", command), ("OK", [secret]))
            finally:
                current_action.reset(token)
            send.assert_called_once_with(secret)
            read.assert_called_once_with()
            text = "\n".join(logs.output)
            for stage in ("imap_send_start", "imap_send_complete", "imap_first_response_line", "imap_read_summary", "imap_response"):
                self.assertIn("stage=" + stage, text)
            self.assertIn("lines=1", text)
            self.assertNotIn(secret.decode(), text)

            with self.assertNoLogs("sigma_mail.action_trace", level="INFO"):
                imap_call("SELECT", command)

    def test_transport_error_propagates_and_trace_context_is_cleared(self):
        session = object.__new__(TimedIMAP4SSL)
        token = current_action.set(ActionTrace("move"))
        try:
            with patch.object(imaplib.IMAP4_SSL, "readline", side_effect=TimeoutError), self.assertLogs(
                "sigma_mail.action_trace", level="INFO"
            ) as logs:
                with self.assertRaises(TimeoutError):
                    imap_call("SELECT", session.readline)
            self.assertIn("status=TimeoutError", "\n".join(logs.output))
            with patch.object(imaplib.IMAP4_SSL, "readline", return_value=b"OK"), self.assertNoLogs(
                "sigma_mail.action_trace", level="INFO"
            ):
                self.assertEqual(session.readline(), b"OK")
        finally:
            current_action.reset(token)
