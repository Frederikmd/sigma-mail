import ssl
import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from sigma_mail.gmail_imap import (
    Access, GmailInbox, InboxScan, MailboxOutcomeUnknown, MoveVerification, RefreshError,
)
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder, GmailReadState, MessageSummary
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
        self.gmail.unread_uids.return_value = (5, 6, 8, 18)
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

    def test_connect_downloads_custom_folders_before_they_are_opened(self):
        projects = Folder("gmail:Projects", "Projects")
        labeled = replace(self.message, id="gmail:test:31:5")
        project = replace(self.other, id="gmail:Projects:42:6")
        self.gmail.list_folders.return_value = (self.label, projects, self.trash)
        scans = {
            "inbox": InboxScan(10, ()),
            self.label.id: InboxScan(31, (5,), self.label.id),
            projects.id: InboxScan(42, (6,), projects.id),
        }
        batches = {
            "inbox": [],
            self.label.id: [[(5, CachedMessage(labeled, self.body))]],
            projects.id: [[(6, CachedMessage(project, "Project message."))]],
        }
        self.gmail.scan.side_effect = scans.__getitem__
        self.gmail.batches.side_effect = lambda scan, _: batches[scan.folder_id]

        with self.service() as service:
            result = service.refresh(self.access, lambda _: None, include_custom_folders=True).result(5)
            self.assertTrue(result.online)
            self.assertIn("Synced 2 of 2 custom Gmail folders.", result.message)

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.folder_messages[self.label.id], (labeled,))
            self.assertEqual(snapshot.folder_messages[projects.id], (project,))
            self.assertEqual(cache.read_body(labeled.id).text, self.body)
            self.assertEqual(cache.read_body(project.id).text, "Project message.")
        self.assertEqual([call.args[0] for call in self.gmail.scan.call_args_list], list(scans))

    def test_partial_custom_folder_sync_keeps_cached_mail_and_reports_failure(self):
        projects = Folder("gmail:Projects", "Projects")
        labeled = replace(self.message, id="gmail:test:31:5")
        self.gmail.list_folders.return_value = (self.label, projects)
        with self.service() as service:
            result = self.refresh(service, self.label, 31, (5,), [[(5, CachedMessage(labeled, self.body))]])
            self.assertTrue(result.refreshed)
            self.gmail.scan.side_effect = [
                InboxScan(10, ()),
                InboxScan(31, (7,), self.label.id),
                InboxScan(42, (), projects.id),
            ]
            self.gmail.batches.return_value = []
            result = service.refresh(self.access, lambda _: None, include_custom_folders=True).result(5)
            self.assertTrue(result.online)
            self.assertIn("Synced 1 of 2 custom Gmail folders.", result.message)
            self.assertIn("Could not sync “test”.", result.message)

        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.snapshot().folder_messages[self.label.id], (labeled,))
            self.assertEqual(cache.read_body(labeled.id).text, self.body)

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

            result = self.refresh(service, self.inbox, 10, (6,), [])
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

    def test_reconnect_reuses_committed_body_and_refreshes_its_read_flag(self):
        def literal(uid, body):
            raw = b"From: sender@example.org\r\nSubject: Fixture\r\n\r\n" + body.encode()
            header = (
                f'{uid} (UID {uid} FLAGS () X-GM-MSGID {96 + uid} '
                f'INTERNALDATE "01-Jan-2026 00:00:00 +0000" RFC822.SIZE {len(raw)} '
                f'BODY[]<0> {{{len(raw)}}}'
            )
            return [(header.encode(), raw), b")"]

        gmail = GmailInbox()
        gmail._session = Mock()
        gmail._session.uid.side_effect = [
            ("OK", literal(5, self.body) + literal(6, "First batch.")),
            OSError("Network disconnected"),
            ("OK", [b"6 7"]),
            ("OK", literal(7, "Downloaded on reconnect.")),
        ]
        gmail.authenticate = Mock()
        gmail.list_folders = Mock(return_value=())
        gmail.scan = Mock(return_value=InboxScan(10, (5, 6, 7)))
        reconnecting = Mock()
        with (
            closing(InboxService(self.path, connect=lambda: nullcontext(gmail))) as service,
            self.assertLogs("sigma_mail.inbox_service", level="WARNING") as log,
            patch("sigma_mail.gmail_imap.BATCH_SIZE", 2),
        ):
            result = service.refresh(self.access, lambda _: None, on_reconnecting=reconnecting).result(5)
            self.assertTrue(result.refreshed)
            self.assertIn("2 from cache", result.message)
            reconnecting.assert_called_once()
            self.assertIn("downloading message bodies (OSError)", log.output[0])
            requests = [call.args for call in gmail._session.uid.call_args_list]
            self.assertEqual([request[1] for request in requests], ["5,6", "7", None, "7"])
            self.assertEqual(requests[2], ("SEARCH", None, "UNSEEN"))
            self.assertTrue(all("BODY.PEEK" in requests[index][2] for index in (0, 1, 3)))
            self.assertEqual(service.read_body(self.message.id).result(5).text, self.body)
            self.assertEqual(service.read_body("10:7").result(5).text, "Downloaded on reconnect.")
            snapshot = service.snapshot().result(5)
            self.assertEqual({mail.id for mail in snapshot.incoming_messages(online=False)}, {"10:5", "10:6", "10:7"})
            self.assertTrue(next(mail for mail in snapshot.messages if mail.id == "10:5").is_read)

    def test_connection_timeout_retries_once_and_certificate_rejection_stops(self):
        for error, attempts, feedback in (
            (TimeoutError(), 2, "Gmail timed out while connecting to Gmail IMAP"),
            (ssl.SSLCertVerificationError(), 1, "Could not verify Gmail’s TLS certificate"),
        ):
            with self.subTest(error=type(error).__name__):
                connect = Mock(side_effect=error)
                with closing(InboxService(self.path, connect=connect)) as service:
                    result = service.refresh(self.access, lambda _: None).result(5)
                    self.assertFalse(result.online)
                    self.assertIn(feedback, result.message)
                    self.assertEqual(connect.call_count, attempts)

    def test_mailbox_action_timeout_leaves_refresh_connection_running(self):
        uids = (5, 6, 7)
        cached = [
            (uid, CachedMessage(replace(self.message, id=f"10:{uid}", gmail_message_id=str(uid)), self.body))
            for uid in uids
        ]
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, cached)
            cache.finish_scan(10)

        started = Event()
        release = Event()
        scan = InboxScan(10, uids)
        self.gmail.scan.return_value = scan

        def first_cache_check(_):
            started.set()
            if not release.wait(5):
                self.fail("The queued mailbox action was not submitted.")
            return uids

        def interrupted_write(*_, **__):
            raise MailboxOutcomeUnknown("Read status outcome unknown.") from TimeoutError()

        self.gmail.unread_uids.side_effect = first_cache_check
        self.gmail.batches.return_value = ()
        action_connection = Mock()
        action_connection.set_read.side_effect = interrupted_write
        connect = Mock(side_effect=[nullcontext(self.gmail), nullcontext(action_connection)])
        reconnecting = Mock()

        with closing(InboxService(self.path, connect=connect)) as service:
            refresh = service.refresh(
                self.access, lambda _: None, on_reconnecting=reconnecting,
                on_folders_ready=lambda: None,
            )
            try:
                self.assertTrue(started.wait(5))
                action = service.set_read(self.access.account, self.inbox, (cached[0][1].summary,), True)
                self.assertIn("outcome unknown", action.result(5).message)
                self.assertFalse(refresh.done())
            finally:
                release.set()
            self.assertTrue(refresh.result(5).refreshed)
            self.assertFalse(service.read_body("10:5").result(5).headers.is_read)
            self.gmail.set_read.assert_not_called()
            action_connection.set_read.assert_called_once()
            action_connection.scan.assert_not_called()
            reconnecting.assert_not_called()

    def test_move_discards_stale_inbox_flags_and_resumes_pending_mail(self):
        already_checked = replace(self.message, id="10:8", gmail_message_id="108")
        moved = replace(self.other, id="gmail:test:42:18")
        new_message = replace(self.other, id="10:7", gmail_message_id="107")
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, [
                (5, CachedMessage(self.message, self.body)),
                (6, CachedMessage(self.other, "Moved body")),
                (8, CachedMessage(already_checked, "Other cached body")),
            ])
            cache.finish_scan(10)

        flag_check_started = Event()
        release_flag_check = Event()
        resumed_scan = Event()
        release_resumed_scan = Event()

        def scan(*_, **__):
            if self.gmail.scan.call_count == 1:
                return InboxScan(10, (5, 6, 8, 7))
            resumed_scan.set()
            if not release_resumed_scan.wait(5):
                self.fail("The cache was not inspected before the resumed scan.")
            return InboxScan(10, (5, 8, 7))

        def check_flags(_):
            if self.gmail.unread_uids.call_count == 1:
                flag_check_started.set()
                if not release_flag_check.wait(5):
                    self.fail("The move did not finish while checking flags.")
                return (6, 8)
            return (8,)

        self.gmail.scan.side_effect = scan
        self.gmail.unread_uids.side_effect = check_flags
        action_connection = Mock()
        action_connection.move.return_value = MoveVerification(
            {6: "moved"}, 42, {6: (18, GmailReadState(self.other.gmail_message_id, False))},
        )
        self.gmail.batches.return_value = [[(7, CachedMessage(new_message, "New body"))]]
        connect = Mock(side_effect=[nullcontext(self.gmail), nullcontext(action_connection)])

        with closing(InboxService(self.path, connect=connect)) as service:
            refresh = service.refresh(self.access, lambda _: None)
            try:
                self.assertTrue(flag_check_started.wait(5))
                action = service.move_messages(self.access.account, self.inbox, self.label, (self.other,))
                self.assertTrue(action.result(5).action_confirmed)
                self.assertFalse(refresh.done())
                release_flag_check.set()
                self.assertTrue(resumed_scan.wait(5))
                snapshot = service.snapshot().result(5)
                self.assertNotIn(self.other.id, {mail.id for mail in snapshot.incoming_messages(online=True)})
                self.assertEqual(snapshot.folder_messages[self.label.id], (moved,))
            finally:
                release_flag_check.set()
                release_resumed_scan.set()
            self.assertTrue(refresh.result(5).refreshed)
            self.assertEqual(self.gmail.scan.call_count, 2)
            self.assertEqual(self.gmail.unread_uids.call_count, 2)
            self.gmail.batches.assert_called_once()
            self.assertEqual(self.gmail.batches.call_args.args[0].uids, (7,))
            self.assertTrue(service.read_body(self.message.id).result(5).headers.is_read)
            self.gmail.move.assert_not_called()
            action_connection.move.assert_called_once()

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual({mail.id for mail in snapshot.incoming_messages(online=False)}, {"10:5", "10:7", "10:8"})
            self.assertEqual(snapshot.folder_messages[self.label.id], (moved,))
            self.assertEqual(cache.read_body(moved.id).text, "Moved body")

    def test_move_discards_an_inflight_empty_destination_scan(self):
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, [(5, CachedMessage(self.message, self.body))])
            cache.finish_scan(10)

        destination_scanned = Event()
        release_empty_scan = Event()
        moved = replace(self.message, id="gmail:test:42:18")

        def finish_batches(scan, _):
            if not destination_scanned.is_set():
                self.assertEqual(scan.uids, ())
                destination_scanned.set()
                if not release_empty_scan.wait(5):
                    self.fail("The move waited for the old destination scan.")
            return []

        self.gmail.scan.side_effect = [InboxScan(42, (), self.label.id), InboxScan(42, (18,), self.label.id)]
        self.gmail.batches.side_effect = finish_batches
        self.gmail.unread_uids.return_value = (18,)
        action_connection = Mock()
        action_connection.move.return_value = MoveVerification(
            {5: "moved"}, 42, {5: (18, GmailReadState("101", False))},
        )
        connect = Mock(side_effect=[nullcontext(self.gmail), nullcontext(action_connection)])
        with closing(InboxService(self.path, connect=connect)) as service:
            refresh = service.refresh(self.access, lambda _: None, self.label.id)
            try:
                self.assertTrue(destination_scanned.wait(5))
                action = service.move_messages(self.access.account, self.inbox, self.label, (self.message,))
                self.assertTrue(action.result(5).action_confirmed)
                snapshot = service.snapshot().result(5)
                self.assertEqual(snapshot.folder_messages[self.label.id], (moved,))
            finally:
                release_empty_scan.set()
            self.assertTrue(refresh.result(5).refreshed)
            self.assertEqual(self.gmail.scan.call_count, 2)
            self.assertEqual(service.snapshot().result(5).folder_messages[self.label.id], (moved,))

    def test_create_folder_survives_an_older_folder_list(self):
        list_started = Event()
        release_list = Event()

        def list_folders():
            list_started.set()
            if not release_list.wait(5):
                self.fail("Folder creation waited for the old folder list.")
            return ()

        self.gmail.list_folders.side_effect = list_folders
        self.gmail.scan.return_value = InboxScan(10, ())
        self.gmail.batches.return_value = []
        action_connection = Mock()
        action_connection.create_folder.return_value = (self.label,)
        connect = Mock(side_effect=[nullcontext(self.gmail), nullcontext(action_connection)])
        with closing(InboxService(self.path, connect=connect)) as service:
            refresh = service.refresh(self.access, lambda _: None)
            try:
                self.assertTrue(list_started.wait(5))
                result = service.create_folder(self.access.account, self.label.name).result(5)
                self.assertTrue(result.action_confirmed)
            finally:
                release_list.set()
            self.assertTrue(refresh.result(5).refreshed)
            self.assertEqual(service.snapshot().result(5).folders, (self.label,))

    def test_unexpected_refresh_exception_logs_stack_without_the_exception_text(self):
        detail = "provider detail that should stay out of the log"
        connect = Mock(side_effect=RuntimeError(detail))
        with (
            closing(InboxService(self.path, connect=connect)) as service,
            self.assertLogs("sigma_mail.inbox_service", level="ERROR") as log,
        ):
            with self.assertRaises(RuntimeError):
                service.refresh(self.access, lambda _: None).result(5)
        output = "\n".join(log.output)
        self.assertIn("Gmail sync raised RuntimeError", output)
        self.assertIn("in _refresh_once", output)
        self.assertNotIn(detail, output)

    def test_list_timeout_reconnects_to_inbox_without_changing_cached_folders(self):
        labeled = replace(self.message, id="gmail:test:31:5")
        with closing(InboxCache(self.path)) as cache:
            cache.save_folders((self.label,))
            cache.begin_scan(self.access.account)
            cache.commit_batch(31, [(5, CachedMessage(labeled, self.body))], self.label.id)
            cache.finish_scan(31, self.label.id)

        self.gmail.list_folders.side_effect = TimeoutError
        self.gmail.scan.return_value = InboxScan(10, (6,))
        self.gmail.batches.return_value = [[(6, CachedMessage(self.other, "New Inbox body"))]]
        connect = Mock(side_effect=lambda: nullcontext(self.gmail))
        with (
            closing(InboxService(self.path, connect=connect)) as service,
            self.assertLogs("sigma_mail.inbox_service", level="WARNING"),
        ):
            result = service.refresh(
                self.access, lambda _: None, self.label.id, include_custom_folders=True,
            ).result(5)
            self.assertTrue(result.online)
            self.assertIn("Inbox refreshed", result.message)
            self.assertIn("folder list was unavailable", result.message)
            self.assertEqual(connect.call_count, 2)
            self.gmail.list_folders.assert_called_once()
            self.gmail.scan.assert_called_once_with("inbox")
            self.assertEqual(service.read_body(self.other.id).result(5).text, "New Inbox body")
            snapshot = service.snapshot().result(5)
            self.assertEqual(snapshot.folders, (self.label,))
            self.assertEqual(snapshot.folder_messages[self.label.id], (labeled,))
            self.assertEqual(service.read_body(labeled.id).result(5).text, self.body)

    def test_large_inbox_saves_recent_body_when_the_full_uid_list_times_out(self):
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, [(5, CachedMessage(self.message, self.body))])
            cache.finish_scan(10)

        gmail = GmailInbox()
        gmail.authenticate = Mock()
        gmail.list_folders = Mock(return_value=())
        gmail._session = Mock()
        gmail._session.select.return_value = ("OK", [b"2800"])
        gmail._session.response.side_effect = [
            ("UIDVALIDITY", [b"10"]), ("EXISTS", [b"2800"]), ("UIDVALIDITY", [b"10"]),
        ]
        gmail._session.fetch.return_value = ("OK", [b"2800 (UID 9000)"])
        raw = b"Subject: Recent before timeout\r\n\r\nRecent body"
        header = (
            f'2800 (UID 9000 FLAGS () X-GM-MSGID 9900 RFC822.SIZE {len(raw)} '
            f'INTERNALDATE "01-Jan-2026 00:00:00 +0000" BODY[]<0> {{{len(raw)}}}'
        ).encode()
        gmail._session.uid.side_effect = [("OK", [(header, raw), b")"]), TimeoutError(), TimeoutError()]
        with (
            closing(InboxService(self.path, connect=lambda: nullcontext(gmail))) as service,
            self.assertLogs("sigma_mail.inbox_service", level="WARNING"),
        ):
            result = service.refresh(self.access, lambda _: None, on_folders_ready=lambda: None).result(5)
            self.assertFalse(result.refreshed)
            self.assertIn("timed out while listing all message IDs", result.message)
            gmail._session.fetch.assert_called_once_with("2785:2800", "(UID)")
            self.assertEqual([call.args[0] for call in gmail._session.uid.call_args_list], ["FETCH", "SEARCH", "SEARCH"])
            self.assertEqual(service.read_body("10:9000").result(5).text, "Recent body")
            snapshot = service.snapshot().result(5)
            self.assertEqual({mail.id for mail in snapshot.incoming_messages(online=False)}, {"10:5", "10:9000"})

    def test_flag_timeout_does_not_block_downloads_and_reconnect_reuses_new_batches(self):
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, [(5, CachedMessage(self.message, self.body))])
            cache.finish_scan(10)

        third = replace(self.other, id="10:7", gmail_message_id="103")
        requested = []

        def bodies(scan, _):
            requested.append(scan.uids)
            if scan.uids == (6, 7):
                yield [(6, CachedMessage(self.other, "Saved before disconnect"))]
                raise TimeoutError()
            self.assertEqual(scan.uids, (7,))
            yield [(7, CachedMessage(third, "Saved after reconnect"))]

        self.gmail.scan.return_value = InboxScan(10, (5, 6, 7))
        self.gmail.unread_uids.side_effect = TimeoutError
        self.gmail.batches.side_effect = bodies
        connect = Mock(side_effect=lambda: nullcontext(self.gmail))
        with closing(InboxService(self.path, connect=connect)) as service:
            result = service.refresh(self.access, lambda _: None).result(5)
            self.assertTrue(result.refreshed)
            self.assertIn("Cached read status may be out of date", result.message)
            self.assertEqual(connect.call_count, 3)
            self.gmail.unread_uids.assert_called_once()
            self.assertEqual(requested, [(6, 7), (7,)])
            snapshot = service.snapshot().result(5)
            self.assertEqual({mail.id for mail in snapshot.incoming_messages(online=True)}, {"10:5", "10:6", "10:7"})

    def test_refresh_checks_read_status_once_for_2800_cached_messages(self):
        uids = tuple(range(1, 2801))
        cached = [
            (uid, CachedMessage(replace(self.message, id=f"10:{uid}", gmail_message_id=str(uid)), self.body))
            for uid in uids
        ]
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.access.account)
            cache.commit_batch(10, cached)
            cache.finish_scan(10)

        gmail = GmailInbox()
        gmail.authenticate = Mock()
        gmail.list_folders = Mock(return_value=())
        gmail._session = Mock()
        gmail._session.select.return_value = ("OK", [])
        gmail._session.response.return_value = ("UIDVALIDITY", [b"10"])
        gmail._session.uid.side_effect = [("OK", [" ".join(map(str, uids)).encode()]), ("OK", [b"8 13"])]

        with closing(InboxService(self.path, connect=lambda: nullcontext(gmail))) as service:
            result = service.refresh(self.access, lambda _: None).result(5)
            self.assertTrue(result.refreshed)
            self.assertIn("2800 from cache", result.message)
            commands = [entry.args for entry in gmail._session.uid.call_args_list]
            self.assertEqual(commands, [("SEARCH", None, "ALL"), ("SEARCH", None, "UNSEEN")])
            snapshot = service.snapshot().result(5)
            self.assertEqual({mail.id for mail in snapshot.messages if not mail.is_read}, {"10:8", "10:13"})

    def test_uidvalidity_change_downloads_the_message_again(self):
        replacement = replace(self.message, id="11:5", gmail_message_id="201")
        with self.service() as service:
            initial = [(5, CachedMessage(self.message, self.body))]
            self.assertTrue(self.refresh(service, self.inbox, 10, (5,), [initial]).refreshed)
            latest = [(5, CachedMessage(replacement, "Different message"))]
            self.assertTrue(self.refresh(service, self.inbox, 11, (5,), [latest]).refreshed)
            self.gmail.unread_uids.assert_not_called()
            self.assertEqual(self.gmail.batches.call_args.args[0].uids, (5,))
            snapshot = service.snapshot().result(5)
            self.assertEqual(snapshot.incoming_messages(online=True), (replacement,))
            self.assertEqual(service.read_body(replacement.id).result(5).text, "Different message")

    def test_confirmed_trash_move_stays_out_of_offline_inbox(self):
        trashed = replace(self.message, id="gmail:Trash:42:8")
        initial = [(5, CachedMessage(self.message, self.body))]
        with self.service() as service:
            self.assertTrue(self.refresh(service, self.inbox, 10, (5,), [initial]).refreshed)
            self.gmail.move.return_value = MoveVerification(
                {5: "moved"}, 42, {5: (8, GmailReadState("101", False))},
            )
            result = service.trash_messages(
                self.access.account, self.inbox, (self.message,)
            ).result(5)
            self.assertTrue(result.online)

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.incoming_messages(online=False), ())
            self.assertEqual(snapshot.folder_messages[self.trash.id], (trashed,))
            self.assertEqual(cache.read_body(trashed.id).text, self.body)

    def test_move_updates_only_verified_memberships_without_downloading_folders(self):
        labeled = replace(self.message, id="gmail:test:42:8", is_read=True)
        with self.service() as service:
            initial = [(5, CachedMessage(self.message, self.body))]
            self.assertTrue(self.refresh(service, self.inbox, 10, (5,), [initial]).refreshed)
            self.gmail.scan.reset_mock()
            self.gmail.batches.reset_mock()
            self.gmail.move.side_effect = MailboxOutcomeUnknown("Move outcome unknown.")
            result = service.move_messages(
                self.access.account, self.inbox, self.label, (self.message,)
            ).result(5)
            self.assertIn("outcome unknown", result.message)
            self.assertFalse(result.action_confirmed)
            self.gmail.move.assert_called_once()
            self.assertEqual(service.snapshot().result(5).incoming_messages(online=False), (self.message,))

            self.gmail.move.side_effect = None
            self.gmail.move.return_value = MoveVerification(
                {5: "in both folders"}, 42, {5: (8, GmailReadState("101", True))},
            )
            result = service.move_messages(
                self.access.account, self.inbox, self.label, (self.message,)
            ).result(5)
            self.assertIn("in both folders", result.message)
            self.assertFalse(result.action_confirmed)
            snapshot = service.snapshot().result(5)
            self.assertEqual(snapshot.incoming_messages(online=False), (self.message,))
            self.assertEqual(snapshot.folder_messages[self.label.id], (labeled,))

            self.gmail.move.return_value = MoveVerification(
                {5: "moved"}, 42, {5: (8, GmailReadState("101", True))},
            )
            result = service.move_messages(
                self.access.account, self.inbox, self.label, (self.message,)
            ).result(5)
            self.assertEqual(result.message, "Moved 1 message to “test” in Gmail.")
            self.assertTrue(result.action_confirmed)
            self.gmail.scan.assert_not_called()
            self.gmail.batches.assert_not_called()

        with closing(InboxCache(self.path)) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(snapshot.incoming_messages(online=False), ())
            self.assertEqual(snapshot.folder_messages[self.label.id], (labeled,))
            self.assertEqual(cache.read_body(labeled.id).text, self.body)
        result = search_cache(self.path, self.body, advanced=False)
        self.assertEqual([mail.id for mail in result.messages], [labeled.id])
