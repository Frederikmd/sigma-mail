import imaplib
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QToolButton

from sigma_mail.composer import ComposerWindow
from sigma_mail.gmail_imap import (
    Access,
    GmailInbox,
    MailboxOutcomeUnknown,
    MailboxRejected,
)
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Draft, Folder
from sigma_mail.widgets import MailboxWindow

ACCOUNT = "account-a@example.org"
SOURCE = "INBOX"
TARGET = '"Review Notes"'
TARGET_ID = "gmail:Review Notes"


class GmailServer:
    def __init__(self) -> None:
        self.folders = {SOURCE: {1: 10, 2: 20}}
        self.current = SOURCE
        self.writes = []
        self.events = []
        self.list_created = True
        self.drop_on_move = False
        self.partial_move = False
        self.rejected_move = False

    def login(self, account, password):
        if (account, password) != (ACCOUNT, "fixture"):
            raise imaplib.IMAP4.error()

    def shutdown(self):
        pass

    def capability(self):
        return "OK", [b"IMAP4rev1 MOVE X-GM-EXT-1"]

    def list(self):
        self.events.append(("LIST",))
        entries = [
            rb'(\HasNoChildren) "/" INBOX',
            rb'(\Trash \HasNoChildren) "/" "[Gmail]/Trash"',
            rb'(\Noselect) "/" "[Gmail]"',
        ]
        if self.list_created:
            entries.extend(
                rb'(\HasNoChildren) "/" ' + label.encode("ascii")
                for label in self.folders
                if label != SOURCE
            )
        return "OK", entries

    def create(self, mailbox):
        self.events.append(("CREATE", mailbox))
        self.writes.append(("CREATE", mailbox))
        self.folders[mailbox] = {}
        return "OK", []

    def select(self, mailbox, readonly=False):
        self.events.append(("SELECT", mailbox, readonly))
        if mailbox not in self.folders:
            return "NO", []
        self.current = mailbox
        return "OK", []

    def response(self, name):
        return name, [b"42"]

    def uid(self, command, *args):
        self.events.append((command, self.current, *args))
        uids = self.folders[self.current]
        if command == "SEARCH":
            if args[1] == "ALL":
                matches = uids
            else:
                assert args[1] == "X-GM-MSGID"
                matches = [
                    uid for uid, identity in uids.items() if identity == int(args[2])
                ]
            return "OK", [" ".join(map(str, matches)).encode("ascii")]
        selected = [int(uid) for uid in args[0].split(",") if int(uid) in uids]
        if command == "MOVE":
            self.writes.append(("MOVE", self.current, args[0], args[1]))
            if self.rejected_move:
                return "NO", []
            for uid in selected[:1] if self.partial_move else selected:
                destination = self.folders[args[1]]
                next_uid = max(destination, default=0) + 1
                destination[next_uid] = uids.pop(uid)
            if self.drop_on_move:
                raise imaplib.IMAP4.abort("fixture disconnected")
            return ("NO" if self.partial_move else "OK"), []
        assert command == "FETCH"
        if args[1] == "(UID X-GM-MSGID)":
            return "OK", [
                f"{uid} (X-GM-MSGID {uids[uid]} UID {uid})".encode("ascii")
                for uid in selected
            ]
        if not selected:
            return "OK", [None]
        uid = selected[0]
        identity = uids[uid]
        raw = (
            f"From: account-b@example.org\r\n"
            f"To: {ACCOUNT}\r\n"
            f"Subject: Fixture message {identity}\r\n\r\n"
            f"Downloaded body {identity}"
        ).encode("ascii")
        metadata = (
            f'{uid} (UID {uid} FLAGS () INTERNALDATE "01-Nov-2026 12:00:00 +0000" '
            f"RFC822.SIZE {len(raw)} BODY[]<0> {{{len(raw)}}}"
        ).encode("ascii")
        return "OK", [(metadata, raw), b")"]


class GmailFolderChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.server = GmailServer()
        connect = patch(
            "sigma_mail.gmail_imap.imaplib.IMAP4_SSL", return_value=self.server
        )
        self.connection = connect.start()
        self.addCleanup(connect.stop)

    def test_creation_requires_readback(self) -> None:
        self.server.list_created = False
        with GmailInbox() as gmail:
            with self.assertRaisesRegex(
                MailboxOutcomeUnknown, "creation outcome unknown"
            ):
                gmail.create_folder("Review Notes")
        self.assertEqual(self.server.events, [("LIST",), ("CREATE", TARGET), ("LIST",)])
        self.assertEqual(self.server.writes, [("CREATE", TARGET)])

    def test_list_handles_escaped_unicode_and_literal_names(self) -> None:
        with GmailInbox() as gmail:
            with patch.object(
                self.server,
                "list",
                return_value=(
                    "OK",
                    [
                        rb'(\HasNoChildren) "/" "Studie &AOU- &- \"Team\""',
                        (rb'(\HasNoChildren) "/" {7}', b"literal"),
                        b"",
                    ],
                ),
            ):
                self.assertEqual(
                    [folder.name for folder in gmail.list_folders()],
                    ["literal", 'Studie å & "Team"'],
                )
            self.assertEqual(gmail.create_folder("Studie å &")[0].name, "Studie å &")
            self.assertEqual(self.server.writes, [("CREATE", '"Studie &AOU- &-"')])

    def test_dropped_move_has_unknown_outcome_and_is_never_retried(self) -> None:
        self.server.folders[TARGET] = {}
        self.server.drop_on_move = True
        with GmailInbox() as gmail:
            with self.assertRaisesRegex(MailboxOutcomeUnknown, "Move outcome unknown"):
                gmail.move("inbox", TARGET_ID, 42, (1, 2))
        self.assertEqual(self.server.writes, [("MOVE", SOURCE, "1,2", TARGET)])

    def test_partial_move_reports_each_message_and_refreshes_both_caches(self) -> None:
        self.server.folders[TARGET] = {}
        self.server.partial_move = True
        with TemporaryDirectory() as directory:
            with closing(InboxService(Path(directory) / "mail.sqlite3")) as service:
                self._refresh(service)
                before = service.snapshot().result(5)
                result = service.move_messages(
                    ACCOUNT,
                    Folder("inbox", "Inbox"),
                    before.folders[0],
                    before.messages,
                    lambda _: None,
                ).result(5)
                self.assertIn("confirmed 1 of 2", result.message)
                self.assertRegex(
                    result.message, r"Fixture message \d+” \(UID \d+\): moved"
                )
                self.assertRegex(
                    result.message, r"Fixture message \d+” \(UID \d+\): still in source"
                )
                after = service.snapshot().result(5)
                self.assertEqual(
                    sum(mail.provider_present for mail in after.messages), 1
                )
                self.assertEqual(len(after.folder_messages[TARGET_ID]), 1)
        self.assertEqual(len(self.server.writes), 1)

    def test_stale_selection_and_confirmed_rejection(self) -> None:
        self.server.folders[TARGET] = {}
        self.server.rejected_move = True
        with GmailInbox() as gmail:
            with self.assertRaisesRegex(MailboxRejected, "identifiers changed"):
                gmail.move("inbox", TARGET_ID, 41, (1, 2))
            self.assertEqual(self.server.writes, [])
            observed = gmail.move("inbox", TARGET_ID, 42, (1, 2))
            self.assertEqual(observed, {1: "still in source", 2: "still in source"})
        self.assertEqual(self.server.writes, [("MOVE", SOURCE, "1,2", TARGET)])

    def test_restart_offline_and_reconnect_with_no_replay(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.addCleanup(app.processEvents)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "local.sqlite3"
        draft = Draft(
            id="local-draft",
            sender=ACCOUNT,
            to="account-b@example.org",
            subject="TP-02 Draft fixture",
            body="Keep offline",
        )

        with closing(InboxService(path)) as service:
            self._refresh(service)
            self.assertTrue(
                service.create_folder(ACCOUNT, "Review Notes").result(5).online
            )
            # Gmail can assign the same folder-scoped UIDs and epochs as Inbox.
            self.server.folders[TARGET][1] = 30
            service.save_draft(draft).result(5)
            self.assertTrue(
                service.refresh(Access(ACCOUNT), lambda _: None, TARGET_ID)
                .result(5)
                .online
            )
            self.assertEqual(
                service.read_body("42:1").result(5).text, "Downloaded body 10"
            )
            self.assertEqual(
                service.read_body(f"{TARGET_ID}:42:1").result(5).text,
                "Downloaded body 30",
            )

        offline = True
        with closing(InboxService(path)) as service:
            window = MailboxWindow(demo=False)
            self.addCleanup(window.deleteLater)
            controller = InboxController(service, window)
            with (
                patch.object(
                    controller, "_network_unavailable", side_effect=lambda: offline
                ),
                patch.object(service._credentials, "read", return_value="fixture"),
                patch.object(window, "prompt_folder_name") as prompt,
                patch.object(
                    window, "choose_move_destination", return_value=TARGET_ID
                ) as choose,
            ):
                saved_writes = self.server.writes.copy()
                connections = self.connection.call_count
                controller.start()
                window.show()
                self._wait_for(window.new_action.isEnabled)
                window.select_message("42:1")
                self._wait_for(
                    lambda: window.body.toPlainText() == "Downloaded body 10"
                )
                self.assertIn("Offline cache", window.demo_status.text())
                self.assertFalse(window.new_folder_action.isEnabled())
                self.assertFalse(window.move_action.isEnabled())
                controller.new_folder()
                controller.move_selected()
                prompt.assert_not_called()
                choose.assert_not_called()
                window.select_folder(TARGET_ID)
                window.select_message(f"{TARGET_ID}:42:1")
                self._wait_for(
                    lambda: window.body.toPlainText() == "Downloaded body 30"
                )
                window.select_folder("drafts")
                window.select_message(draft.id)
                self._wait_for(window.edit_draft_action.isEnabled)
                window.edit_draft_action.trigger()
                editor = next(
                    item
                    for item in window.findChildren(ComposerWindow)
                    if item.isVisible()
                )
                self.assertEqual(editor.body_field.toPlainText(), "Keep offline")
                editor.body_field.setPlainText("Edited offline")
                editor.save_button.click()
                self._wait_for(
                    lambda: editor.save_status.text() == "Draft saved on this device."
                )
                self.assertTrue(editor.close())
                self.assertEqual(self.connection.call_count, connections)

                offline = False
                controller._reachability_changed()
                self.assertFalse(window.new_folder_action.isEnabled())
                window.refresh_action.trigger()
                self._wait_for(window.new_folder_action.isEnabled)
                self.assertEqual(self.server.writes, saved_writes)
                self.assertEqual(self.server.folders[SOURCE], {1: 10, 2: 20})
                self.assertEqual(
                    service.read_draft(draft.id).result(5).body, "Edited offline"
                )

                window.select_folder("inbox")
                for row in range(2):
                    window.messages.topLevelItem(row).setSelected(True)
                self.assertTrue(window.move_action.isEnabled())
                self.assertTrue(
                    all(
                        any(
                            button.defaultAction() is action and button.isVisible()
                            for button in window.findChildren(QToolButton)
                        )
                        for action in (window.new_folder_action, window.move_action)
                    )
                )
                offline = True
                controller._reachability_changed()
                self.assertFalse(window.new_folder_action.isEnabled())
                self.assertFalse(window.move_action.isEnabled())
                self.assertEqual(len(window.messages.selectedItems()), 2)
                offline = False
                controller._reachability_changed()
                window.refresh_action.trigger()
                self._wait_for(window.move_action.isEnabled)
                self.assertEqual(self.server.writes, saved_writes)

                window.move_action.trigger()
                self._wait_for(
                    lambda: "Moved 2 messages" in window.action_status.text()
                )
                self.assertEqual(window.messages.topLevelItemCount(), 0)
                self.assertEqual(self.server.folders[SOURCE], {})
                self.assertEqual(
                    set(self.server.folders[TARGET].values()), {10, 20, 30}
                )
                self.assertEqual(len(self.server.writes), len(saved_writes) + 1)
                window.select_folder(TARGET_ID)
                self._wait_for(
                    lambda: "Review Notes refreshed" in window.action_status.text()
                )
                self.assertEqual(window.messages.topLevelItemCount(), 3)
                self.assertTrue(window.close())

    def _refresh(self, service):
        result = service.refresh(Access(ACCOUNT, "fixture"), lambda _: None).result(5)
        self.assertTrue(result.online, result.message)

    def _wait_for(self, condition):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if condition():
                return
            QTest.qWait(10)
        self.fail("Mailbox did not reach the expected state.")
