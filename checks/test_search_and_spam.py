import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder, MessageSummary
from sigma_mail.search_worker import search_cache


class SearchAndSpamChecks(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "mail.sqlite3"
        date = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = []
        for uid, body in enumerate(("Room a.b", "Room axb"), 1):
            summary = MessageSummary(
                f"1:{uid}",
                "Alice <alice@example.org>",
                ("review@example.org",),
                f"Message {uid}",
                date,
                False,
            )
            rows.append((uid, CachedMessage(summary, body)))
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan("owner@example.org")
            cache.commit_batch(1, rows)
            cache.finish_scan(1)

    def test_literal_boolean_and_regex_search(self):
        cases = (
            ("a.b", False, {"1:1"}),
            ('sender:"Alice" AND (body:"axb" OR body:"missing")', True, {"1:2"}),
            (r"body:/a.b$/", True, {"1:1", "1:2"}),
        )
        for query, advanced, expected in cases:
            with self.subTest(query=query):
                result = search_cache(self.path, query, advanced)
                self.assertEqual(result.error, "")
                self.assertEqual({message.id for message in result.messages}, expected)

    def test_invalid_search_reports_an_error(self):
        result = search_cache(self.path, "body:/[/", advanced=True)
        self.assertIn("Invalid query", result.error)

    def test_whitelist_bypasses_classifier_after_reopen(self):
        with closing(InboxService(self.path)) as service:
            service.change_whitelist("alice@EXAMPLE.ORG", True).result(5)

        with (
            closing(InboxService(self.path)) as service,
            patch("sigma_mail.inbox_service.predict") as classifier,
        ):
            self.assertEqual(service._classify(lambda _: None), "")
            classifier.assert_not_called()
            snapshot = service.snapshot().result(5)
            self.assertEqual(snapshot.classified_ids, {"1:1", "1:2"})
            self.assertFalse(snapshot.spam_ids)

    def test_manual_spam_correction_persists(self):
        with closing(InboxService(self.path)) as service:
            with patch("sigma_mail.inbox_service.predict", return_value=[True, True]):
                self.assertEqual(service._classify(lambda _: None), "")
            snapshot = service.snapshot().result(5)
            self.assertEqual(snapshot.spam_ids, {"1:1", "1:2"})
            message = next(mail for mail in snapshot.messages if mail.id == "1:1")
            service.correct_spam(message, False).result(5)

        with (
            closing(InboxService(self.path)) as service,
            patch("sigma_mail.inbox_service.predict") as classifier,
        ):
            self.assertEqual(service._classify(lambda _: None), "")
            classifier.assert_not_called()
            self.assertEqual(service.snapshot().result(5).spam_ids, {"1:2"})

    def test_adding_whitelist_relabels_only_matching_model_spam(self):
        junk = Folder("gmail:Junk", "Gmail Spam", role="junk")
        junk_id = f"{junk.id}:1:1"
        with closing(InboxCache(self.path)) as cache:
            cache.change_whitelist("alice@example.org", True)
            example = cache.snapshot().messages[0]
            other = replace(example, id="1:3", sender="Bob <bob@example.org>")
            junk_mail = replace(example, id=junk_id, gmail_message_id="101")
            cache.begin_scan(cache.account)
            cache.commit_batch(1, [(3, CachedMessage(other, "Other sender"))])
            cache.save_folders((junk,))
            cache.begin_scan(cache.account)
            cache.commit_batch(
                1, [(1, CachedMessage(junk_mail, "Provider Junk"))], junk.id
            )
            cache.finish_scan(1, junk.id)
            cache.store_classification("1:1", True, "model")
            cache.store_classification("1:2", True, "manual")
            cache.store_classification("1:3", True, "model")
            cache.store_classification("101", True, "model")

        connect = Mock()
        with closing(InboxService(self.path, connect=connect)) as service:
            service.change_whitelist("alice@EXAMPLE.ORG", True).result(5)
        connect.assert_not_called()
        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.spam_ids, {"1:2", "1:3"})
            self.assertEqual(snapshot.classified_ids, {"1:1", "1:2", "1:3", junk_id})
            self.assertEqual(snapshot.folder_messages[junk.id], (junk_mail,))
