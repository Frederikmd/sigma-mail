import imaplib
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from checks.test_gmail_folders import ACCOUNT, SOURCE, TARGET, TARGET_ID, GmailServer
from sigma_mail.gmail_imap import Access
from sigma_mail.inbox_cache import InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder
from sigma_mail.widgets import MailboxWindow

TRASH = '"[GoogleMail]/Papierkorb"'
TRASH_ID = "gmail:[GoogleMail]/Papierkorb"
INBOX = Folder("inbox", "Inbox")


class ReadTrashServer(GmailServer):
    def __init__(self) -> None:
        super().__init__()
        self.folders[TARGET] = {11: 10}
        self.folders[TRASH] = {}
        self.read = set()
        self.advertise_trash = True
        self.drop_on_store = False
        self.apply_store = True

    def list(self):
        status, entries = super().list()
        entries = [
            entry
            for entry in entries
            if rb"\Trash" not in entry and not entry.endswith(TRASH.encode("ascii"))
        ]
        if self.advertise_trash:
            entries.append(rb'(\HasNoChildren \Trash) "/" ' + TRASH.encode("ascii"))
        return status, entries

    def uid(self, command, *args):
        if command == "STORE":
            uids, operation, flags = args
            self.writes.append((command, self.current, *args))
            assert flags == r"(\Seen)"
            assert operation in ("+FLAGS.SILENT", "-FLAGS.SILENT")
            identities = {
                self.folders[self.current][int(uid)] for uid in uids.split(",")
            }
            if self.apply_store:
                if operation == "+FLAGS.SILENT":
                    self.read.update(identities)
                else:
                    self.read.difference_update(identities)
            if self.drop_on_store:
                raise imaplib.IMAP4.abort("fixture interrupted after STORE")
            return "OK", []

        if command == "FETCH" and args[1] == "(UID FLAGS X-GM-MSGID)":
            self.events.append((command, self.current, *args))
            messages = self.folders[self.current]
            return "OK", [
                f"{uid} (UID {uid} FLAGS ({self._seen(messages[uid])}) "
                f"X-GM-MSGID {messages[uid]})".encode("ascii")
                for uid in map(int, args[0].split(","))
                if uid in messages
            ]

        status, entries = super().uid(command, *args)
        if command == "FETCH" and entries and isinstance(entries[0], tuple):
            uid = int(args[0])
            identity = self.folders[self.current][uid]
            metadata, body = entries[0]
            flags = f"FLAGS ({self._seen(identity)}) X-GM-MSGID {identity}"
            entries[0] = (metadata.replace(b"FLAGS ()", flags.encode("ascii")), body)
        return status, entries

    def _seen(self, identity: int) -> str:
        return r"\Seen" if identity in self.read else ""


class GmailReadTrashChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ReadTrashServer()
        connect = patch(
            "sigma_mail.gmail_imap.imaplib.IMAP4_SSL", return_value=self.server
        )
        connect.start()
        self.addCleanup(connect.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "local.sqlite3"

    def test_store_acknowledgement_alone_does_not_change_cached_read_state(
        self,
    ) -> None:
        self.server.apply_store = False
        with closing(InboxService(self.path)) as service:
            self._refresh(service)
            message = service.snapshot().result(5).messages[0]
            result = service.set_read(ACCOUNT, INBOX, (message,), True).result(5)
            self.assertIn("confirms 0 of 1", result.message)
            self.assertFalse(service.read_body(message.id).result(5).headers.is_read)
            self.assertEqual(len(self.server.writes), 1)

    def test_confirmed_remote_flag_is_reported_when_cache_write_fails(self) -> None:
        with closing(InboxService(self.path)) as service:
            self._refresh(service)
            message = service.snapshot().result(5).messages[0]
            with patch.object(
                InboxCache, "save_read_states", side_effect=sqlite3.OperationalError()
            ):
                result = service.set_read(ACCOUNT, INBOX, (message,), True).result(5)
            self.assertIn("Gmail confirms 1 message marked as read", result.message)
            self.assertIn("cache could not update", result.message)
            self.assertFalse(service.read_body(message.id).result(5).headers.is_read)
            self._refresh(service)
            self.assertTrue(service.read_body(message.id).result(5).headers.is_read)
            self.assertEqual(len(self.server.writes), 1)

    def test_interrupted_writes_are_unknown_and_refresh_does_not_replay_them(
        self,
    ) -> None:
        self.server.drop_on_store = True
        self.server.drop_on_move = True
        with closing(InboxService(self.path)) as service:
            self._refresh(service)
            message = service.snapshot().result(5).messages[0]
            read = service.set_read(ACCOUNT, INBOX, (message,), True).result(5)
            self.assertIn("Read status outcome unknown", read.message)
            self.assertFalse(read.online)
            self.assertFalse(service.read_body(message.id).result(5).headers.is_read)

            trashed = service.trash_messages(
                ACCOUNT, INBOX, (message,), lambda _: None
            ).result(5)
            self.assertIn("Move outcome unknown", trashed.message)
            self.assertFalse(trashed.online)
            self.assertTrue(
                service.read_body(message.id).result(5).headers.provider_present
            )

            self._refresh(service)
            self._refresh(service, TRASH_ID)
            snapshot = service.snapshot().result(5)
            self.assertFalse(
                next(
                    mail for mail in snapshot.messages if mail.id == message.id
                ).provider_present
            )
            self.assertTrue(snapshot.folder_messages[TRASH_ID][0].is_read)
            self.assertEqual(
                [write[0] for write in self.server.writes], ["STORE", "MOVE"]
            )

    def test_trash_role_migrates_and_missing_provider_trash_disables_write(
        self,
    ) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE gmail_folders (id TEXT PRIMARY KEY, name TEXT, present INTEGER)"
            )
            db.execute(
                "INSERT INTO gmail_folders VALUES (?, ?, 1)",
                (TARGET_ID, "Review Notes"),
            )
        with closing(InboxService(self.path)) as service:
            self.assertEqual(service.snapshot().result(5).folders[0].role, "mail")
            self._refresh(service)
            snapshot = service.snapshot().result(5)
            trash = next(
                folder for folder in snapshot.folders if folder.role == "trash"
            )
            self.assertEqual(trash.id, TRASH_ID)
            self.server.advertise_trash = False
            result = service.trash_messages(
                ACCOUNT, INBOX, snapshot.messages, lambda _: None
            ).result(5)
            self.assertIn("did not identify a single Trash folder", result.message)
            self.assertFalse(self.server.writes)
        with closing(InboxService(self.path)) as service:
            folders = service.snapshot().result(5).folders
            self.assertEqual(
                {
                    (folder.id, folder.role, folder.provider_present)
                    for folder in folders
                },
                {(TARGET_ID, "mail", True), (TRASH_ID, "trash", False)},
            )

    def test_actions_update_counts_and_actual_trash_view_then_stay_offline(
        self,
    ) -> None:
        app = QApplication.instance() or QApplication([])
        self.addCleanup(app.processEvents)
        with closing(InboxService(self.path)) as service:
            self._refresh(service)
            self._refresh(service, TARGET_ID)
            window = MailboxWindow(demo=False)
            self.addCleanup(window.deleteLater)
            controller = InboxController(service, window)
            disconnected = False
            with patch.object(
                controller, "_network_unavailable", side_effect=lambda: disconnected
            ):
                controller.start()
                window.show()
                self._wait_for(window.refresh_action.isEnabled)
                window.refresh_action.trigger()
                self._wait_for(window.new_folder_action.isEnabled)
                uid = "42:1"
                window.select_message(uid)
                self.assertEqual(window.mark_read_action.text(), "Mark as read")
                self.assertEqual(window.mark_unread_action.text(), "Mark as unread")
                self.assertEqual(window.delete_action.text(), "Move to Trash")
                self.assertEqual(
                    self._folder_text(window, "inbox"), "Inbox (2; 2 unread)"
                )
                self.assertEqual(
                    self._folder_text(window, TARGET_ID), "Review Notes (1; 1 unread)"
                )

                window.mark_read_action.trigger()
                self._wait_for(window.mark_unread_action.isEnabled)
                self.assertTrue(
                    window.messages.selectedItems()[0].text(0).startswith("[Read]")
                )
                self.assertEqual(
                    self._folder_text(window, "inbox"), "Inbox (2; 1 unread)"
                )
                self.assertEqual(
                    self._folder_text(window, TARGET_ID), "Review Notes (1; 0 unread)"
                )
                self.assertEqual(self.server.read, {10})
                window.mark_unread_action.trigger()
                self._wait_for(window.mark_read_action.isEnabled)
                self.assertTrue(
                    window.messages.selectedItems()[0].text(0).startswith("[Unread]")
                )
                self.assertEqual(
                    self._folder_text(window, "inbox"), "Inbox (2; 2 unread)"
                )
                self.assertEqual(self.server.read, set())

                window.delete_action.trigger()
                self._wait_for(
                    lambda: "to “Trash” in Gmail" in window.action_status.text()
                )
                self.assertEqual(self.server.folders[SOURCE], {2: 20})
                self.assertEqual(self.server.folders[TRASH], {1: 10})
                self.assertEqual(window.messages.topLevelItemCount(), 1)
                self.assertEqual(
                    self._folder_text(window, TRASH_ID), "Trash (1; 1 unread)"
                )
                window.select_folder(TRASH_ID)
                self._wait_for(
                    lambda: "Trash refreshed." in window.action_status.text()
                )
                window.select_message(f"{TRASH_ID}:{uid}")
                self._wait_for(
                    lambda: window.body.toPlainText() == "Downloaded body 10"
                )
                self.assertFalse(window.delete_action.isEnabled())

                disconnected = True
                controller._reachability_changed()
                writes = self.server.writes.copy()
                self.assertFalse(window.mark_read_action.isEnabled())
                self.assertFalse(window.mark_unread_action.isEnabled())
                self.assertFalse(window.delete_action.isEnabled())
                controller.set_selected_read(True)
                window.select_folder("inbox")
                window.select_message("42:2")
                self.assertFalse(window.delete_action.isEnabled())
                controller.trash_selected()
                disconnected = False
                controller._reachability_changed()
                window.refresh_action.trigger()
                self._wait_for(window.delete_action.isEnabled)
                self.assertEqual(self.server.writes, writes)
                self.assertEqual(
                    [write[0] for write in writes], ["STORE", "STORE", "MOVE"]
                )
                self.assertTrue(window.close())

    def test_confirmed_trash_move_stays_out_of_offline_inbox(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.addCleanup(app.processEvents)
        with closing(InboxService(self.path)) as service:
            self._refresh(service)
            # Another downloaded message leaves Inbox without a verified Trash move.
            del self.server.folders[SOURCE][2]
            window = MailboxWindow(demo=False)
            self.addCleanup(window.deleteLater)
            controller = InboxController(service, window)
            disconnected = False
            with patch.object(
                controller, "_network_unavailable", side_effect=lambda: disconnected
            ):
                controller.start()
                window.show()
                self._wait_for(window.refresh_action.isEnabled)
                window.refresh_action.trigger()
                self._wait_for(window.new_folder_action.isEnabled)
                window.select_message("42:1")
                window.delete_action.trigger()
                self._wait_for(
                    lambda: "to “Trash” in Gmail" in window.action_status.text()
                )
                self.assertEqual(self.server.folders[SOURCE], {})
                self.assertEqual(self.server.folders[TRASH], {1: 10})
                self.assertEqual(window.messages.topLevelItemCount(), 0)

                disconnected = True
                controller._reachability_changed()
                self.assertIn("Offline cache", window.demo_status.text())
                self.assertEqual(
                    self._folder_text(window, "inbox"), "Inbox (1; 1 unread)"
                )
                self.assertEqual(window.messages.topLevelItemCount(), 1)
                self.assertEqual(
                    window.messages.topLevelItem(0).text(1), "Fixture message 20"
                )
                self.assertIn("[Cached only]", window.messages.topLevelItem(0).text(0))
                window.select_folder(TRASH_ID)
                self.assertEqual(window.messages.topLevelItemCount(), 1)
                window.select_message(f"{TRASH_ID}:42:1")
                self._wait_for(
                    lambda: window.body.toPlainText() == "Downloaded body 10"
                )
                self.assertTrue(window.close())

    def _refresh(self, service: InboxService, folder_id: str = "inbox") -> None:
        result = service.refresh(
            Access(ACCOUNT, "fixture"), lambda _: None, folder_id
        ).result(5)
        self.assertTrue(result.online, result.message)

    def _folder_text(self, window: MailboxWindow, folder_id: str) -> str:
        for row in range(window.folders.count()):
            item = window.folders.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == folder_id:
                return item.text()
        self.fail(f"Folder {folder_id} was not shown.")

    def _wait_for(self, condition) -> None:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if condition():
                return
            QTest.qWait(10)
        self.fail("Mailbox did not reach the expected state.")
