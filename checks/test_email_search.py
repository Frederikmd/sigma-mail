import multiprocessing
import os
import time
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from checks.search_fixture import SearchGate, no_network, seed_cache
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Draft, Submission
from sigma_mail.search_service import SearchService
from sigma_mail.widgets import MailboxWindow


def stalled_worker(path, query, advanced, channel) -> None:
    path.with_suffix(".started").write_text(str(os.getpid()), encoding="ascii")
    time.sleep(30)


def exited_worker(path, query, advanced, channel) -> None:
    pass


class EmailSearchChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QApplication.instance() or QApplication([])
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "search.sqlite3"
        seed_cache(self.path)

    def test_tc08_cached_fields_literals_logic_regex_and_invalid_queries(self) -> None:
        cases = (
            (False, "a.b", "A"),
            (False, "BOB REVIEWER", "AC"),
            (True, 'sender:"alice student"', "AB"),
            (True, 'sender:"dan@example.org"', "C"),
            (True, r"sender:/^alice@example\.org$/", "AB"),
            (True, 'recipient:"bob reviewer"', "AC"),
            (True, 'recipient:"carol@example.org"', "BD"),
            (True, 'body:"review"', "AB"),
            (True, 'recipient:"bob" AND (body:"review" OR NOT sender:"alice")', "AC"),
            (True, 'sender:"alice" OR sender:"dan" AND NOT recipient:"bob"', "AB"),
            (True, "body:/Q[0-9][.]/", "ABC"),
            (True, "sender:/Q[0-9][.]/", ""),
            (True, r'body:"\"notes\"" AND body:/team\/notes/', "C"),
            (True, 'body:"no-match-08"', ""),
        )
        with closing(SearchService(self.path)) as service:
            for advanced, query, expected in cases:
                with self.subTest(query=query):
                    result = service.start(query, advanced).result(10)
                    self.assertEqual(result.error, "")
                    self.assertEqual(
                        {item.subject for item in result.messages},
                        {f"S-{letter}" for letter in expected},
                    )
            for query in (
                "body:/[/",
                'sender:"alice" and body:"review"',
                'NOT (body:"review"',
                'subject:"text"',
            ):
                with self.subTest(query=query):
                    self.assertIn(
                        "Invalid query", service.start(query, True).result(10).error
                    )

        with self._mailbox() as (_, window):
            self._search(window, 'body:"review"')
            self._wait_for(lambda: self._subjects(window) == {"S-A", "S-B"})
            self._search(window, "body:/[/")
            self._wait_for(lambda: "Invalid query" in window.search_status.text())
            self.assertEqual(self._subjects(window), {"S-A", "S-B"})
            self._search(window, 'body:"no-match-08"')
            self._wait_for(lambda: "No matches." in window.search_status.text())
            self.assertEqual(self._subjects(window), set())

    def test_tc09_delayed_results_are_discarded_after_cancel_and_replacement(
        self,
    ) -> None:
        with self._mailbox() as (gate, window):
            self._search(window, 'body:"archive"')
            self._wait_for(lambda: self._subjects(window) == {"S-D"})
            gate.hold_next = True
            self._search(window, 'body:"review"')
            self._wait_for(lambda: gate.held is not None)
            self.assertTrue(window.search_input.isEnabled())
            window.cancel_search_button.click()
            gate.deliver()
            self.assertEqual(self._subjects(window), {"S-D"})
            self.assertIn("Search cancelled", window.search_status.text())

            gate.hold_next = True
            self._search(window, 'body:"review"')
            self._wait_for(lambda: gate.held is not None)
            self._search(window, 'body:"meeting"')
            self._wait_for(lambda: self._subjects(window) == {"S-C"})
            gate.deliver()
            self.assertEqual(self._subjects(window), {"S-C"})

    def test_process_deadline_cancellation_and_failures(self) -> None:
        with closing(
            SearchService(self.path, timeout=2, worker=stalled_worker)
        ) as service:
            pending = service.start("review", False)
            started = self.path.with_suffix(".started")
            self._wait_for(lambda: started.exists() and started.stat().st_size > 0)
            cancelled_pid = int(started.read_text(encoding="ascii"))
            service.cancel()
            self.assertIn("cancelled", pending.result(3).error)
            self.assertNotIn(
                cancelled_pid,
                {child.pid for child in multiprocessing.active_children()},
            )
            started.unlink()
            self.assertIn("timed out", service.start("review", False).result(5).error)
            timed_out_pid = int(started.read_text(encoding="ascii"))
            self.assertNotIn(
                timed_out_pid,
                {child.pid for child in multiprocessing.active_children()},
            )

        missing_db = self.path.with_name("missing.sqlite3")
        with self._mailbox() as (gate, window):
            self._search(window, 'body:"archive"')
            self._wait_for(lambda: self._subjects(window) == {"S-D"})
            worker = gate.controller._service._search
            with patch.object(worker, "_worker", exited_worker):
                self._search(window, 'body:"review"')
                self._wait_for(lambda: "worker" in window.search_status.text())
                self.assertEqual(self._subjects(window), {"S-D"})
            with patch.object(worker, "_path", missing_db):
                self._search(window, 'body:"review"')
                self._wait_for(
                    lambda: "local mail cache" in window.search_status.text()
                )
                self.assertEqual(self._subjects(window), {"S-D"})
        self.assertFalse(missing_db.exists())

    def test_search_opens_local_sent_and_excludes_drafts(self) -> None:
        sent = Draft(
            "sent-fixture",
            "local@example.org",
            to="Lee <lee@example.org>",
            subject="Saved sent copy",
            body="Local only token",
        )
        draft = Draft(
            "draft-fixture", "local@example.org", subject="Draft only", body=sent.body
        )
        with closing(InboxCache(self.path)) as cache:
            cache.save_draft(sent)
            cache.save_draft(draft)
            cache.begin_submission("attempt", sent, "<search-fixture@example.org>")
            cache.record_submission("attempt", Submission("accepted", "Accepted"))
        with self._mailbox() as (_, window):
            self._search(window, 'body:"local only token"')
            self._wait_for(lambda: self._subjects(window) == {"Saved sent copy"})
            window.select_message(sent.id)
            self._wait_for(lambda: window.body.toPlainText() == sent.body)

    def test_incomplete_cache_is_visible_on_matches_and_no_results(self) -> None:
        with closing(InboxCache(self.path)) as cache:
            summary = cache.snapshot().messages[0]
            cache.begin_scan(cache.account)
            cache.commit_batch(
                1, [(5, CachedMessage(replace(summary, id="1:5"), None))]
            )
        with self._mailbox() as (_, window):
            self._search(window, 'body:"archive"')
            self._wait_for(lambda: self._subjects(window) == {"S-D"})
            self.assertIn("Incomplete cache: 1", window.list_state.text())
            window.select_message("1:4")
            self.assertIn("Incomplete cache: 1", window.list_state.text())
            self._search(window, "body:/[/")
            self._wait_for(lambda: "Invalid query" in window.search_status.text())
            self.assertIn("Incomplete cache: 1", window.list_state.text())
            self._search(window, 'body:"nothing here"')
            self._wait_for(lambda: "No results" in window.list_state.text())
            self.assertIn("Incomplete cache: 1", window.list_state.text())

    @contextmanager
    def _mailbox(self):
        with closing(InboxService(self.path, connect=no_network)) as service:
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            gate = SearchGate(controller)
            controller.start()
            window.show()
            try:
                self._wait_for(window.search_button.isEnabled)
                yield gate, window
            finally:
                window.close()
                window.deleteLater()
                self.app.processEvents()

    @staticmethod
    def _search(window: MailboxWindow, query: str) -> None:
        window.search_mode.setCurrentText("Advanced")
        window.search_input.setText(query)
        window.search_button.click()

    @staticmethod
    def _subjects(window: MailboxWindow) -> set[str]:
        return {
            window.messages.topLevelItem(i).text(1)
            for i in range(window.messages.topLevelItemCount())
        }

    def _wait_for(self, condition) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if condition():
                return
            QTest.qWait(10)
        self.fail("The search did not reach the expected state.")
