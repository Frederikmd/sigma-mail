import os
import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from sigma_mail.gmail_imap import Access, InboxScan
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder, MessageSummary
from sigma_mail.spam_filter import SpamUnavailable
from sigma_mail.widgets import MailboxWindow


class SpamViewChecks(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = directory / "mail.sqlite3"
        self.access = Access("owner@example.org", "fixture")
        self.junk = Folder("gmail:[Gmail]/Spam", "Gmail Spam", role="junk")
        inbox_spam = self.message("1:1", "101", "Spam from Inbox")
        junk_spam = self.message(f"{self.junk.id}:2:4", "104", "Spam from Gmail Spam")
        self.batches = {
            "inbox": [
                (1, inbox_spam),
                (2, self.message("1:2", "102", "Ham from Inbox")),
            ],
            self.junk.id: [
                (3, self.message(f"{self.junk.id}:2:3", "103", "Ham from Gmail Spam")),
                (4, junk_spam),
                (5, replace(inbox_spam, summary=replace(inbox_spam.summary, id=f"{self.junk.id}:2:5"))),
            ],
        }
        self.gmail = Mock()
        self.gmail.list_folders.return_value = (self.junk,)
        self.gmail.scan.side_effect = lambda folder: InboxScan(
            1 if folder == "inbox" else 2, tuple(uid for uid, _ in self.batches[folder]), folder
        )
        self.gmail.batches.side_effect = lambda scan, _: [self.batches[scan.folder_id]]

    def message(self, message_id, gmail_id, body):
        summary = MessageSummary(
            message_id, "sender@example.org", (self.access.account,), body,
            datetime(2026, 1, 1, tzinfo=timezone.utc), False, gmail_message_id=gmail_id,
        )
        return CachedMessage(summary, body)

    def refresh(self, service):
        result = service.refresh(self.access, lambda _: None).result(5)
        self.assertTrue(result.refreshed)
        return result

    def offline_mailbox(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.app = QApplication.instance() or QApplication([])
        service = self.enterContext(closing(InboxService(self.path)))
        window = MailboxWindow(demo=False)
        self.addCleanup(window.deleteLater)
        controller = InboxController(service, window)
        controller._snapshot = service.snapshot().result(5)
        controller._render_folders()
        return service, window, controller

    @staticmethod
    def folders(window):
        return {
            item.data(Qt.ItemDataRole.UserRole): item.text()
            for item in (window.folders.item(row) for row in range(window.folders.count()))
        }

    def test_inbox_is_readable_while_spam_check_is_pending(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        finish_check = Event()
        custom = Folder("gmail:Work", "Work")
        self.batches[custom.id] = [(1, self.message("gmail:Work:2:1", "105", "Work mail"))]
        self.gmail.list_folders.return_value = (self.junk, custom)

        def predict(bodies, **_):
            finish_check.wait(5)
            return [body.startswith("Spam") for body in bodies]

        def wait_for(condition):
            until = monotonic() + 5
            while monotonic() < until:
                app.processEvents()
                if condition():
                    return
                sleep(0.01)
            self.fail("The mailbox did not show the expected pending or classified messages.")

        with (
            closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service,
            patch("sigma_mail.inbox_service.predict", side_effect=predict),
        ):
            window = MailboxWindow(demo=False)
            self.addCleanup(window.deleteLater)
            controller = InboxController(service, window)
            controller._network_info = None
            controller._start_refresh(self.access, include_custom_folders=True)
            try:
                wait_for(lambda: window.messages.topLevelItemCount() == 2)
                self.assertEqual(controller._selected_ids(), ())
                self.assertEqual({mail.id for mail in controller._folder_messages("inbox")}, {"1:1", "1:2"})
                folders = self.folders(window)
                self.assertEqual(folders["review"], "Needs review (2; 2 unread)")
                self.assertEqual(folders[custom.id], "Work (1; 1 unread)")
                (ham,) = window.messages.findItems("Ham from Inbox", Qt.MatchFlag.MatchExactly, 1)
                window.messages.setCurrentItem(ham)
                wait_for(lambda: window.body.toPlainText() == "Ham from Inbox")
                self.assertEqual(window.content_state.text(), "Spam check pending.")
            finally:
                finish_check.set()

            wait_for(lambda: self.folders(window).get("spam") == "Spam (2; 2 unread)")
            self.assertEqual({mail.id for mail in controller._folder_messages("inbox")}, {
                "1:2", f"{self.junk.id}:2:3",
            })
            self.assertEqual({mail.id for mail in controller._folder_messages("spam")}, {
                "1:1", f"{self.junk.id}:2:4",
            })
            self.assertEqual(controller._selected_ids(), ("1:2",))
            self.assertNotIn("review", self.folders(window))
            self.gmail.move.assert_not_called()
            window.close()

    def test_inbox_and_spam_use_local_decisions_from_both_sources(self):
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            result = self.refresh(service)
            self.assertIn("Downloaded 3 messages from Gmail Spam.", result.message)
            with patch("sigma_mail.inbox_service.predict", side_effect=lambda bodies, **_: [
                body.startswith("Spam") for body in bodies
            ]) as predict:
                self.assertEqual(service.classify_spam(lambda _: None).result(5), "")
                self.assertEqual(len(predict.call_args.args[0]), 4)

        service, window, controller = self.offline_mailbox()
        names = self.folders(window)
        self.assertEqual(names["spam"], "Spam (2; 2 unread)")
        self.assertEqual(names["inbox"], "Inbox (2; 2 unread)")
        self.assertNotIn("review", names)
        self.assertNotIn(self.junk.id, names)
        self.assertNotIn("recovered", names)
        spam = controller._folder_messages("spam")
        self.assertEqual({mail.id for mail in spam}, {"1:1", f"{self.junk.id}:2:4"})
        inbox = {mail.id: mail for mail in controller._folder_messages("inbox")}
        self.assertEqual(set(inbox), {"1:2", f"{self.junk.id}:2:3"})
        recovered = inbox[f"{self.junk.id}:2:3"]
        content = service.read_body(recovered.id).result(5)
        controller._show_received_message(recovered, content)
        self.assertEqual(window.body.toPlainText(), "Ham from Gmail Spam")
        self.assertEqual(window.content_state.text(), "Stored in Gmail Spam.")

        controller._online = True
        controller._network_info = None
        controller._account = self.access.account
        controller._select_folder("inbox")
        window.restore_message_selection({recovered.id})
        self.assertEqual(controller._mutable_selection(), ((self.junk, (recovered,)),))

    def test_manual_not_spam_overrides_model_and_survives_refresh_and_restart(self):
        junk_copy = self.batches[self.junk.id][1][1]
        moved = junk_copy.summary
        inbox_copy = replace(moved, id="1:6")
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            self.refresh(service)
            with patch("sigma_mail.inbox_service.predict", return_value=[True] * 4):
                service.classify_spam(lambda _: None).result(5)
            service.correct_spam(moved, False).result(5)
            self.batches[self.junk.id].remove((4, junk_copy))
            self.batches["inbox"].append((6, replace(junk_copy, summary=inbox_copy)))
            self.refresh(service)
        with closing(InboxCache(self.path)) as cache:
            cache.save_model_results([("104", "sender@example.org", True)])
        _, _, controller = self.offline_mailbox()
        self.assertEqual(controller._folder_messages("inbox"), (inbox_copy,))
        self.assertNotIn("104", {mail.gmail_message_id for mail in controller._folder_messages("spam")})
        self.gmail.move.assert_not_called()

    def test_unavailable_or_incomplete_model_leaves_messages_in_needs_review(self):
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            self.refresh(service)
            with patch("sigma_mail.inbox_service.predict", side_effect=SpamUnavailable("Unavailable")):
                self.assertEqual(service.classify_spam(lambda _: None).result(5), "Unavailable")
            self.assertFalse(service.snapshot().result(5).classified_ids)
            with patch("sigma_mail.inbox_service.predict", return_value=[None] * 4):
                service.classify_spam(lambda _: None).result(5)
        service, window, controller = self.offline_mailbox()
        self.assertEqual(self.folders(window)["review"], "Needs review (4; 4 unread)")
        self.assertEqual(controller._folder_messages("spam"), ())
        self.assertEqual(controller._folder_messages("inbox"), ())
        content = service.read_body(f"{self.junk.id}:2:3").result(5)
        self.assertEqual(content.text, "Ham from Gmail Spam")

    def test_existing_recovered_cache_routes_to_inbox_without_resync(self):
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            self.refresh(service)
        with closing(InboxCache(self.path)) as cache:
            cache.save_folders((replace(self.junk, name="Gmail Spam to review"),))
            cache.store_classification("103", False, "whitelist")
        _, window, controller = self.offline_mailbox()
        (message,) = controller._folder_messages("inbox")
        self.assertEqual(message.id, f"{self.junk.id}:2:3")
        self.assertNotIn("recovered", self.folders(window))
