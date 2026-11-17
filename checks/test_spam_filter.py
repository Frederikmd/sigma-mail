import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from checks.search_fixture import seed_cache
from checks.test_gmail_folders import ACCOUNT, SOURCE, TARGET, TARGET_ID
from checks.test_gmail_read_trash import TRASH, ReadTrashServer
from sigma_mail.gmail_imap import Access
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.spam_filter import SpamUnavailable
from sigma_mail.widgets import MailboxWindow

JUNK = '"[GoogleMail]/U&APg-nsket"'
JUNK_ID = "gmail:[GoogleMail]/U&APg-nsket"


class IncomingServer(ReadTrashServer):
    def __init__(self):
        super().__init__()
        self.folders[SOURCE] = {1: 10, 2: 20}
        self.folders[JUNK] = {1: 30, 2: 20, 3: 40, 4: 50}
        self.folders[TARGET] = {}

    def list(self):
        status, entries = super().list()
        entries = [entry for entry in entries if not entry.endswith(JUNK.encode())]
        entries.append(rb'(\HasNoChildren \jUnK) "/" ' + JUNK.encode())
        return status, entries

    def uid(self, command, *args):
        status, entries = super().uid(command, *args)
        if command == "FETCH" and entries and isinstance(entries[0], tuple):
            metadata, body = entries[0]
            if self.folders[self.current][int(args[0])] == 50:
                entries[0] = (metadata, body.replace(b"account-b@", b"account-w@"))
        return status, entries


class SpamIngestionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mail.sqlite3"
        self.server = IncomingServer()
        connect = patch(
            "sigma_mail.gmail_imap.imaplib.IMAP4_SSL", return_value=self.server
        )
        connect.start()
        self.addCleanup(connect.stop)

    def refresh(self, service):
        result = service.refresh(Access(ACCOUNT, "fixture"), lambda _: None).result(5)
        self.assertTrue(result.online, result.message)
        return result

    def controller(self, service, *, online):
        window = MailboxWindow(demo=False)
        self.addCleanup(window.close)
        controller = InboxController(service, window)
        controller._snapshot = service.snapshot().result(5)
        controller._account = ACCOUNT
        controller._online = online
        return controller

    @staticmethod
    def identities(controller, folder):
        return [mail.gmail_message_id for mail in controller._folder_messages(folder)]

    @staticmethod
    def classify(bodies):
        return [body.endswith(("30", "50")) for body in bodies]

    def test_refresh_ingests_both_sources_and_preserves_labels_across_restart(self):
        with closing(InboxService(self.path)) as service:
            service.change_whitelist("account-w@EXAMPLE.ORG", True).result(5)
            with patch(
                "sigma_mail.inbox_service.predict", side_effect=self.classify
            ) as model:
                result = self.refresh(service)
                self.assertIn("Gmail Spam refreshed", result.message)
                self.assertCountEqual(
                    model.call_args.args[0],
                    [
                        "Downloaded body 10",
                        "Downloaded body 20",
                        "Downloaded body 30",
                        "Downloaded body 40",
                    ],
                )
                controller = self.controller(service, online=True)
                self.assertCountEqual(
                    self.identities(controller, "inbox"), ["10", "20", "40", "50"]
                )
                self.assertEqual(self.identities(controller, "spam"), ["30"])
                junk_spam = controller._folder_messages("spam")[0]
                self.assertEqual(junk_spam.id, f"{JUNK_ID}:42:1")
                self.assertEqual(
                    service.read_body(junk_spam.id).result(5).text, "Downloaded body 30"
                )
                service.correct_spam(junk_spam, False).result(5)
                junk_ham = next(
                    mail
                    for mail in controller._folder_messages("inbox")
                    if mail.gmail_message_id == "40"
                )
                service.correct_spam(junk_ham, True).result(5)
                # Identity and manual classification survive a change of remote UID.
                self.server.folders[JUNK][9] = self.server.folders[JUNK].pop(1)
                self.refresh(service)
                model.assert_called_once()
            self.assertEqual(self.server.writes, [])
        with closing(InboxService(self.path)) as service:
            controller = self.controller(service, online=False)
            self.assertEqual(service.whitelist().result(5), ("account-w@example.org",))
            self.assertCountEqual(
                self.identities(controller, "inbox"), ["10", "20", "30", "50"]
            )
            self.assertEqual(self.identities(controller, "spam"), ["40"])
            corrected = next(
                mail
                for mail in controller._folder_messages("inbox")
                if mail.gmail_message_id == "30"
            )
            self.assertEqual(corrected.id, f"{JUNK_ID}:42:9")

    def test_model_failure_leaves_junk_available_and_unclassified_until_retry(self):
        with closing(InboxService(self.path)) as service:
            with patch(
                "sigma_mail.inbox_service.predict",
                side_effect=SpamUnavailable("Spam filtering unavailable."),
            ):
                result = self.refresh(service)
            self.assertIn("Spam filtering unavailable", result.message)
            controller = self.controller(service, online=True)
            self.assertCountEqual(self.identities(controller, "inbox"), ["10", "20"])
            self.assertCountEqual(
                self.identities(controller, JUNK_ID), ["30", "40", "50"]
            )
            self.assertEqual(self.identities(controller, "spam"), [])
            junk = next(
                mail
                for mail in controller._folder_messages(JUNK_ID)
                if mail.gmail_message_id == "30"
            )
            self.assertEqual(
                service.read_body(junk.id).result(5).text, "Downloaded body 30"
            )
            with closing(InboxService(self.path)) as offline:
                offline_controller = self.controller(offline, online=False)
                self.assertCountEqual(
                    self.identities(offline_controller, JUNK_ID), ["30", "40", "50"]
                )
                offline.correct_spam(junk, True).result(5)
            with patch("sigma_mail.inbox_service.predict", side_effect=self.classify):
                self.refresh(service)
            controller._snapshot = service.snapshot().result(5)
            self.assertCountEqual(self.identities(controller, "spam"), ["30", "50"])
            self.assertEqual(self.identities(controller, JUNK_ID), [])
            self.assertEqual(self.server.writes, [])

    def test_actions_use_remote_mailbox_and_uid_from_local_views(self):
        with closing(InboxService(self.path)) as service:
            with patch("sigma_mail.inbox_service.predict", side_effect=self.classify):
                self.refresh(service)
            controller = self.controller(service, online=True)
            controller._render_folders()
            for index in range(controller._window.messages.topLevelItemCount()):
                item = controller._window.messages.topLevelItem(index)
                if item.data(0, Qt.ItemDataRole.UserRole) in (
                    "42:1",
                    f"{JUNK_ID}:42:3",
                ):
                    item.setSelected(True)
            selection = controller._mutable_selection()
            self.assertEqual({source.id for source, _ in selection}, {"inbox", JUNK_ID})
            result = service.set_read_selection(ACCOUNT, selection, True).result(5)
            self.assertTrue(result.online, result.message)
            self.assertCountEqual(
                [entry[:3] for entry in self.server.writes],
                [("STORE", SOURCE, "1"), ("STORE", JUNK, "3")],
            )
            controller._folder_id = "spam"
            controller._render_messages(keep_selection=False)
            for index in range(controller._window.messages.topLevelItemCount()):
                item = controller._window.messages.topLevelItem(index)
                if item.data(0, Qt.ItemDataRole.UserRole) == f"{JUNK_ID}:42:1":
                    item.setSelected(True)
            target = controller._mail_folder(TARGET_ID)
            result = service.move_selection(
                ACCOUNT, controller._mutable_selection(), target, lambda _: None
            ).result(5)
            self.assertTrue(result.online, result.message)
            self.assertEqual(self.server.writes[-1], ("MOVE", JUNK, "1", TARGET))
            controller._snapshot = service.snapshot().result(5)
            controller._render_messages(keep_selection=False)
            self.assertEqual(self.identities(controller, "spam"), ["50"])
            controller._window.messages.topLevelItem(0).setSelected(True)
            result = service.move_selection(
                ACCOUNT, controller._mutable_selection(), None, lambda _: None
            ).result(5)
            self.assertTrue(result.online, result.message)
            self.assertEqual(self.server.writes[-1], ("MOVE", JUNK, "4", TRASH))
            controller._snapshot = service.snapshot().result(5)
            controller._online = False
            self.assertEqual(self.identities(controller, "spam"), [])
            self.assertEqual(controller._mutable_selection(), ())


class SpamChecks(unittest.TestCase):
    def test_classification_whitelist_and_manual_override_persist(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mail.sqlite3"
            seed_cache(path)
            with closing(InboxService(path)) as service:
                service.change_whitelist("Alice <alice@EXAMPLE.ORG>", True).result(5)
                with patch(
                    "sigma_mail.inbox_service.predict", return_value=[True, False]
                ) as model:
                    result = service._network.submit(
                        service._classify, lambda _: None
                    ).result(5)
                    self.assertEqual(result, "")
                    bodies = model.call_args.args[0]
                    self.assertEqual(len(bodies), 2)
                    self.assertFalse(any("Review Q" in body for body in bodies))
                snapshot = service.snapshot().result(5)
                self.assertEqual(snapshot.spam_ids, frozenset({"1:3"}))
                message = next(mail for mail in snapshot.messages if mail.id == "1:3")
                service.correct_spam(message, False).result(5)
                with patch("sigma_mail.inbox_service.predict") as model:
                    service._network.submit(service._classify, lambda _: None).result(5)
                    model.assert_not_called()
            with closing(InboxService(path)) as service:
                self.assertFalse(service.snapshot().result(5).spam_ids)
                self.assertEqual(service.whitelist().result(5), ("alice@example.org",))

    def test_missing_model_keeps_mail_and_whitelist_bypasses_inference(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mail.sqlite3"
            seed_cache(path)
            with closing(InboxService(path)) as service:
                with patch(
                    "sigma_mail.inbox_service.predict",
                    side_effect=SpamUnavailable("Unavailable"),
                ):
                    result = service._network.submit(
                        service._classify, lambda _: None
                    ).result(5)
                self.assertEqual(result, "Unavailable")
                snapshot = service.snapshot().result(5)
                self.assertEqual(len(snapshot.messages), 4)
                self.assertFalse(snapshot.spam_ids)
                for sender in (
                    "alice@example.org",
                    "dan@example.org",
                    "eve@example.org",
                ):
                    service.change_whitelist(sender, True).result(5)
                with patch("sigma_mail.inbox_service.predict") as model:
                    service._network.submit(service._classify, lambda _: None).result(5)
                    model.assert_not_called()
