import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from sigma_mail.gmail_imap import Access, InboxScan, RefreshError
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder, MessageSummary
from sigma_mail.search_worker import search_cache


class OfflineMembershipChecks(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "mail.sqlite3"
        self.access = Access("owner@example.org", "fixture")
        self.inbox = Folder("inbox", "Inbox")
        self.label = Folder("gmail:test", "test")
        self.trash = Folder("gmail:Trash", "Trash", role="trash")
        self.gmail = Mock()
        self.gmail.list_folders.return_value = (self.label, self.trash)
        self.message = MessageSummary(
            "10:5", "Alerts <alerts@example.org>", (self.access.account,),
            "Security alert", datetime(2026, 1, 1, tzinfo=timezone.utc), False,
            gmail_message_id="101",
        )
        self.other = replace(self.message, id="10:6", gmail_message_id="102")
        self.body = "The original downloaded body."

    def service(self):
        return closing(InboxService(self.path, connect=lambda: nullcontext(self.gmail)))

    def refresh(self, service, folder, epoch, uids, batches):
        self.gmail.scan.return_value = InboxScan(epoch, uids, folder.id)
        self.gmail.batches.side_effect = None
        self.gmail.batches.return_value = batches
        return service.refresh(self.access, lambda _: None, folder.id).result(5)

    def test_completed_inbox_refresh_hides_only_stale_membership(self):
        labeled = replace(self.message, id="gmail:test:31:5")
        other_batch = [(6, CachedMessage(self.other, "A different alert."))]
        initial = [(5, CachedMessage(self.message, self.body)), *other_batch]
        label_batch = [(5, CachedMessage(labeled, None, "Body unavailable."))]

        with self.service() as service:
            result = self.refresh(service, self.inbox, 10, (5, 6), [initial])
            self.assertTrue(result.refreshed)
            result = self.refresh(service, self.label, 31, (5,), [label_batch])
            self.assertTrue(result.refreshed)
            snapshot = service.snapshot().result(5)
            self.assertIn(self.message, snapshot.incoming_messages(online=False))
            self.assertIn(labeled, snapshot.folder_messages[self.label.id])

            result = self.refresh(service, self.inbox, 10, (6,), [other_batch])
            self.assertTrue(result.refreshed)

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.incoming_messages(online=True), (self.other,))
            self.assertEqual(snapshot.incoming_messages(online=False), (self.other,))
            self.assertEqual(snapshot.folder_messages[self.label.id], (labeled,))
            body = cache.read_body(labeled.id)
            self.assertEqual(body.headers, labeled)
            self.assertEqual(body.text, self.body)
            self.assertEqual(cache.read_body(self.message.id).text, self.body)
        result = search_cache(self.path, self.body, advanced=False)
        self.assertEqual([mail.gmail_message_id for mail in result.messages], ["101"])

    def test_failed_or_short_refresh_preserves_last_known_inbox(self):
        initial = [(5, CachedMessage(self.message, self.body))]
        with self.service() as service:
            self.assertTrue(self.refresh(service, self.inbox, 10, (5,), [initial]).refreshed)
            self.gmail.scan.return_value = InboxScan(10, (6, 7))
            batch = [(6, CachedMessage(self.other, "A different alert."))]

            def interrupted_batches(*_):
                yield batch
                raise RefreshError("Connection lost during download.")

            for batches in (interrupted_batches, lambda *_: iter([batch])):
                with self.subTest(batches=batches):
                    self.gmail.batches.side_effect = batches
                    result = service.refresh(self.access, lambda _: None).result(5)
                    self.assertFalse(result.refreshed)
                    self.assertFalse(result.online)

        with closing(InboxCache(self.path)) as cache:
            self.assertIn(self.message, cache.snapshot().incoming_messages(online=False))

    def test_confirmed_trash_move_stays_out_of_offline_inbox(self):
        trashed = replace(self.message, id="gmail:Trash:42:8")
        initial = [(5, CachedMessage(self.message, self.body))]
        with self.service() as service:
            self.assertTrue(self.refresh(service, self.inbox, 10, (5,), [initial]).refreshed)
            self.gmail.move.return_value = {5: "moved"}
            self.gmail.scan.side_effect = [InboxScan(10, ()), InboxScan(42, (8,), self.trash.id)]
            self.gmail.batches.side_effect = [[], [[(8, CachedMessage(trashed, self.body))]]]
            result = service.trash_messages(
                self.access.account, self.inbox, (self.message,), lambda _: None
            ).result(5)
            self.assertTrue(result.online)

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.incoming_messages(online=False), ())
            self.assertEqual(snapshot.folder_messages[self.trash.id], (trashed,))
            self.assertEqual(cache.read_body(trashed.id).text, self.body)
