import os
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PyQt6.QtCore import QItemSelectionModel, Qt
from PyQt6.QtWidgets import QApplication

from sigma_mail.gmail_imap import Access, GmailInbox, InboxScan
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Draft, MessageSummary, Submission
from sigma_mail.search_worker import search_cache
from sigma_mail.widgets import MailboxWindow


class SentSyncChecks(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = directory / "mail.sqlite3"
        self.access = Access("owner@example.org", "fixture")
        protocol = GmailInbox()
        protocol._session = Mock()
        protocol._session.list.return_value = ("OK", [rb'(\HasNoChildren \Sent) "/" "[Gmail]/Sendt"'])
        (self.sent,) = protocol.list_folders()
        self.assertEqual(self.sent.id, "gmail:[Gmail]/Sendt")
        self.gmail = Mock()
        self.gmail.list_folders.return_value = (self.sent,)
        self.gmail.scan.side_effect = lambda folder: (
            InboxScan(2, (9, 8, 7), self.sent.id) if folder == self.sent.id else InboxScan(1, ())
        )
        self.copies = {
            9: self.message(9, "109", "<from-app@example.org>", "Unique shared body"),
            8: self.message(8, "108", "<from-web@example.org>", "Written in webmail"),
            7: self.message(7, "107", "<older@example.org>", "Older message"),
        }
        self.gmail.batches.side_effect = lambda scan, _: [
            [(uid, self.copies[uid]) for uid in scan.uids]
        ]

    def message(self, uid, gmail_id, message_id, body):
        return CachedMessage(
            MessageSummary(
                f"{self.sent.id}:2:{uid}", self.access.account, ("a@example.org",),
                "Same subject", datetime(2026, 1, 1, tzinfo=timezone.utc), True,
                internet_message_id=message_id, gmail_message_id=gmail_id,
            ),
            body,
        )

    def seed_submission(self, cache, draft_id, body):
        draft = Draft(draft_id, self.access.account, to="a@example.org", subject="Same subject", body=body)
        cache.save_for_send(draft, None)
        cache.begin_submission(draft_id, draft, f"<{draft_id}@example.org>")
        cache.record_submission(draft_id, Submission("accepted", "Accepted"))

    def test_sent_refresh_reconciles_exact_id_and_both_kinds_open_offline(self):
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            self.seed_submission(cache, "from-app", "Unique shared body")
            self.seed_submission(cache, "pending", "Awaiting provider copy")
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            result = service.refresh(self.access, lambda _: None).result(5)
            self.assertTrue(result.online)
            self.assertIn("Downloaded 3 messages from Gmail Sent.", result.message)
        self.gmail.scan.assert_any_call(self.sent.id)
        self.gmail.find_sent.assert_not_called()

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        with closing(InboxService(self.path)) as offline:
            window = MailboxWindow(demo=False)
            controller = InboxController(offline, window)
            controller._snapshot = offline.snapshot().result(5)
            controller._folder_id = "sent"
            controller._render_folders()
            self.assertEqual(window.folders.currentItem().text(), "Sent (4; 0 unread)")
            self.assertEqual(
                {mail.id for mail in controller._folder_messages("sent")},
                {"from-app", "pending", self.copies[8].summary.id, self.copies[7].summary.id},
            )
            cases = (
                ("from-app", "Unique shared body", "Confirmed in Gmail Sent."),
                ("pending", "Awaiting provider copy", "Awaiting confirmation in Gmail Sent."),
                (self.copies[8].summary.id, "Written in webmail", ""),
            )
            for message_id, body, notice in cases:
                tree = window.messages
                item = next(
                    tree.topLevelItem(index) for index in range(tree.topLevelItemCount())
                    if tree.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole) == message_id
                )
                tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.ClearAndSelect)
                deadline = monotonic() + 5
                while window.body.toPlainText() != body and monotonic() < deadline:
                    app.processEvents()
                    sleep(0.01)
                self.assertEqual(window.body.toPlainText(), body)
                if notice:
                    self.assertIn(notice, window.content_state.text())
                else:
                    self.assertEqual(window.content_state.text(), "")
            window.close()
        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.unreconciled_sent(), (("pending", "<pending@example.org>"),))
        result = search_cache(self.path, "Unique shared body", advanced=False)
        self.assertEqual([mail.id for mail in result.messages], ["from-app"])

    def test_sent_download_cap_preserves_still_listed_older_cache(self):
        with closing(InboxCache(self.path)) as cache:
            cache.save_folders((self.sent,))
            cache.begin_scan(self.access.account)
            cache.commit_batch(2, [(7, self.copies[7])], self.sent.id)
            cache.finish_scan(2, self.sent.id)
        with (
            closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service,
            patch("sigma_mail.inbox_service.SENT_DOWNLOAD_LIMIT", 2),
        ):
            result = service.refresh(self.access, lambda _: None).result(5)
            self.assertIn("Downloaded 2 messages from Gmail Sent.", result.message)
            self.assertEqual(self.gmail.batches.call_args.args[0].uids, (9, 8))
            snapshot = service.snapshot().result(5)
            self.assertEqual(len(snapshot.sent_messages(online=True)), 3)
            self.assertTrue(all(mail.provider_present for mail in snapshot.sent_messages(online=False)))

    def test_partial_sent_refresh_does_not_duplicate_or_confirm_a_submission(self):
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            self.seed_submission(cache, "from-app", "Unique shared body")
        self.gmail.batches.side_effect = lambda scan, _: (
            [[(9, self.copies[9])]] if scan.folder_id == self.sent.id else []
        )
        with closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail))) as service:
            result = service.refresh(self.access, lambda _: None).result(5)
            self.assertFalse(result.refreshed)
            snapshot = service.snapshot().result(5)
            (message,) = snapshot.sent_messages(online=False)
            self.assertEqual(message.id, "from-app")
            self.assertIsNone(message.gmail_message_id)
