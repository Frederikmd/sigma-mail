import os
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from sigma_mail.gmail_imap import Access, BATCH_SIZE, GmailIMAPConnection, GmailInbox, InboxScan, MoveVerification
from sigma_mail.inbox_cache import PENDING_BODY, CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Folder, GmailReadState, MessageSummary
from sigma_mail.widgets import MailboxWindow


class ProgressiveSyncChecks(unittest.TestCase):
    def test_recent_body_preview_avoids_second_header_fetch(self):
        account = "fixture@example.org"
        path = Path(self.enterContext(TemporaryDirectory())) / "mail.sqlite3"

        def scan(folder_id, *, on_recent):
            on_recent(InboxScan(1, (2,), folder_id))
            return InboxScan(1, (2, 1), folder_id)

        def bodies(scan_result, _cancelled):
            yield [
                (uid, CachedMessage(MessageSummary(
                    f"1:{uid}", "sender@example.org", (account,), "Mail",
                    datetime.now(timezone.utc), False, gmail_message_id=str(uid),
                ), f"Body {uid}"))
                for uid in scan_result.uids
            ]

        inbox = Mock()
        inbox.list_folders.return_value = ()
        inbox.scan.side_effect = scan
        inbox.batches.side_effect = bodies
        with closing(InboxService(path, connect=lambda: nullcontext(inbox))) as service:
            result = service.refresh(
                Access(account, "synthetic-password"), lambda _: None, on_folders_ready=lambda: None,
            ).result(5)
            self.assertTrue(result.refreshed)
            inbox.preview_headers.assert_not_called()
            self.assertEqual([call.args[0].uids for call in inbox.batches.call_args_list], [(2,), (1,)])
            self.assertEqual(service.read_body("1:2").result(5).text, "Body 2")
            self.assertEqual(service.read_body("1:1").result(5).text, "Body 1")

    def test_throttle_saves_current_batch_pauses_refresh_and_allows_verified_move(self):
        account = "fixture@example.org"
        path = Path(self.enterContext(TemporaryDirectory())) / "mail.sqlite3"
        source, destination = Folder("inbox", "Inbox"), Folder("gmail:Work", "Work")
        summary = MessageSummary(
            "1:1", "sender@example.org", (account,), "Cached mail",
            datetime.now(timezone.utc), False, gmail_message_id="1001",
        )
        transport = object.__new__(GmailIMAPConnection)
        inbox = GmailInbox()
        inbox._session = transport
        inbox.authenticate = Mock()
        inbox.list_folders = Mock(return_value=(destination,))
        inbox.scan = Mock(return_value=InboxScan(1, (1, 2)))
        blocked_fetch = Mock()

        def batches(*_):
            with patch.object(GmailIMAPConnection.__base__, "_get_response", return_value=b"A1 OK [THROTTLED] slow down"):
                transport._get_response()
            yield [(1, CachedMessage(summary, "Saved body"))]
            transport.send(b"A2 UID FETCH 2")
            blocked_fetch()

        inbox.batches = batches
        actions = Mock()
        actions.move.return_value = MoveVerification(
            {1: "moved"}, 2, {1: (5, GmailReadState("1001", False))},
        )
        connect = Mock(side_effect=[nullcontext(inbox), nullcontext(actions)])
        with closing(InboxService(path, connect=connect)) as service:
            result = service.refresh(Access(account, "synthetic-password"), lambda _: None).result(5)
            self.assertTrue(result.online)
            self.assertFalse(result.refreshed)
            self.assertIn("Background sync paused", result.message)
            blocked_fetch.assert_not_called()
            self.assertEqual(service.read_body(summary.id).result(5).text, "Saved body")

            retry = service.refresh(Access(account), lambda _: None).result(5)
            self.assertIn("Background sync paused", retry.message)
            connect.assert_called_once()
            service._check_imap_cooldown("other@example.org")

            moved = service.move_messages(account, source, destination, (summary,)).result(5)
            self.assertTrue(moved.action_confirmed)
            actions.move.assert_called_once()
            self.assertEqual(service.read_body("gmail:Work:2:5").result(5).text, "Saved body")

    def test_large_inbox_yields_to_folder_mail_and_online_action(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        root = Path(self.enterContext(TemporaryDirectory()))
        work = Folder("gmail:Work", "Work")
        account = "fixture@example.org"
        now = datetime.now(timezone.utc)
        ids = {"inbox": tuple(range(2800, 0, -1)), work.id: tuple(range(48, 0, -1))}
        first_inbox = Event()
        next_inbox = Event()
        rest_of_inbox = Event()
        first_work = Event()
        move_started = Event()
        finish_move = Event()
        requests = []
        fetched = {folder: [] for folder in ids}
        read_uids = set()

        def message(folder: str, uid: int, *, preview: bool = False) -> CachedMessage:
            key = f"1:{uid}" if folder == "inbox" else f"{folder}:1:{uid}"
            identity = str(uid + (10000 if folder == work.id else 0))
            summary = MessageSummary(
                key, "sender@example.org", (account,), f"{folder} {uid}", now,
                folder == "inbox" and uid in read_uids,
                gmail_message_id="10020" if folder == "inbox" and uid == 9000 else identity,
            )
            if preview:
                return CachedMessage(summary, None, PENDING_BODY)
            return CachedMessage(summary, f"Body {folder} {uid}")

        def scan(folder, **_):
            sleep(0.015)
            requests.append(("scan", folder))
            return InboxScan(1, ids[folder], folder)

        def batches(scan_result, cancelled):
            folder = scan_result.folder_id
            for offset in range(0, len(scan_result.uids), BATCH_SIZE):
                batch = scan_result.uids[offset : offset + BATCH_SIZE]
                if folder == "inbox" and not fetched[folder]:
                    first_inbox.wait(8)
                elif folder == "inbox" and len(fetched[folder]) == BATCH_SIZE:
                    next_inbox.wait(8)
                elif folder == "inbox":
                    rest_of_inbox.wait(8)
                elif folder == work.id and not fetched[folder]:
                    first_work.wait(8)
                if cancelled.is_set():
                    return
                sleep(0.005)
                fetched[folder].extend(batch)
                requests.append(("bodies", folder))
                yield [(uid, message(folder, uid)) for uid in batch]

        def mark_read(folder, epoch, uids, value, *, known_states):
            self.assertEqual((folder, epoch, uids, value), ("inbox", 1, (2800,), True))
            requests.append(("marked read", folder))
            read_uids.update(uids)
            return {2800: GmailReadState("2800", True)}

        def move(folder, destination, epoch, uids, *, known_states):
            self.assertEqual((folder, destination, epoch, uids), (work.id, "inbox", 1, (20,)))
            requests.append(("moved", folder))
            move_started.set()
            if not finish_move.wait(8):
                self.fail("The GUI did not respond while Move was waiting for Gmail.")
            ids[work.id] = tuple(uid for uid in ids[work.id] if uid != 20)
            ids["inbox"] = (9000, *ids["inbox"])
            return MoveVerification({20: "moved"}, 1, {20: (9000, GmailReadState("10020", False))})

        gmail = Mock()
        gmail.list_folders.return_value = (work,)
        gmail.scan.side_effect = scan
        gmail.batches.side_effect = batches
        gmail.preview_headers.side_effect = lambda scan_result, missing: [
            (uid, message(scan_result.folder_id, uid, preview=True)) for uid in missing[:32]
        ]
        def unread(_):
            folder_id = gmail.scan.call_args.args[0]
            return tuple(uid for uid in ids[folder_id] if not message(folder_id, uid).summary.is_read)

        gmail.unread_uids.side_effect = unread
        actions = Mock()
        actions.set_read.side_effect = mark_read
        actions.move.side_effect = move
        connect = Mock(side_effect=[nullcontext(gmail), nullcontext(actions), nullcontext(actions)])

        def wait_for(condition):
            until = monotonic() + 8
            while monotonic() < until:
                app.processEvents()
                if condition():
                    return
                sleep(0.002)
            self.fail("The mailbox did not reach the expected synchronization state.")

        def select_message(window, subject):
            (item,) = window.messages.findItems(subject, Qt.MatchFlag.MatchExactly, 1)
            window.messages.setCurrentItem(item)

        with (
            closing(InboxService(root / "mail.sqlite3", connect=connect)) as service,
            patch("sigma_mail.inbox_service.predict", side_effect=lambda bodies, **_: [False] * len(bodies)),
        ):
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller._network_info = None
            started = monotonic()
            controller._start_refresh(Access(account, "synthetic"), include_custom_folders=True)
            try:
                wait_for(lambda: window.folders.findItems("Work", Qt.MatchFlag.MatchStartsWith))
                folders_time = monotonic() - started
                self.assertEqual(fetched["inbox"], [])
                self.assertTrue(window.new_folder_action.isEnabled())
                first_inbox.set()
                wait_for(lambda: window.messages.findItems("inbox 2800", Qt.MatchFlag.MatchExactly, 1))
                select_message(window, "inbox 2800")
                wait_for(lambda: window.body.toPlainText() == "Body inbox 2800")
                first_mail_time = monotonic() - started
                self.assertTrue(controller._refreshing)
                self.assertTrue(window.mark_read_action.isEnabled())
                controller.set_selected_read(True)
                wait_for(lambda: window.mailbox_action_status.text().startswith("Gmail confirms"))
                window.select_folder(work.id)
                next_inbox.set()
                wait_for(lambda: window.messages.findItems(f"{work.id} 20", Qt.MatchFlag.MatchExactly, 1))
                self.assertEqual(fetched[work.id], [])
                select_message(window, f"{work.id} 20")
                wait_for(lambda: window.content_state.text() == "Downloading message body…")
                first_work.set()
                wait_for(lambda: window.body.toPlainText() == f"Body {work.id} 20")
                self.assertIn(20, fetched[work.id][:BATCH_SIZE + 1])
                self.assertLess(requests.index(("marked read", "inbox")), requests.index(("scan", work.id)))
                self.assertLess(len(fetched["inbox"]), 2800)
                sessions_before_move = connect.call_count
                with patch.object(window, "choose_move_destination", return_value="inbox"):
                    controller.move_selected()
                pending_status = f"Moving “{work.id} 20” to “Inbox” in Gmail…"
                wait_for(lambda: move_started.is_set() and window.mailbox_action_status.text() == pending_status)
                self.assertEqual(connect.call_count, sessions_before_move + 1)
                window.select_folder("inbox")
                select_message(window, "inbox 2800")
                wait_for(lambda: window.body.toPlainText() == "Body inbox 2800")
                self.assertEqual(window.mailbox_action_status.text(), pending_status)
                window.select_folder("drafts")
                wait_for(lambda: controller._folder_id == "drafts")
                window.select_folder(work.id)
                finish_move.set()
                wait_for(lambda: window.mailbox_action_status.text().startswith("Moved 1 message"))
                self.assertTrue(controller._refreshing)
            finally:
                for gate in (first_inbox, next_inbox, first_work, rest_of_inbox, finish_move):
                    gate.set()

            wait_for(lambda: not controller._refreshing and controller._connect.isEnabled())
            total_time = monotonic() - started
            self.assertEqual(set(fetched["inbox"]), set(range(1, 2801)))
            self.assertLessEqual(len(fetched["inbox"]), 2800 + 2 * BATCH_SIZE)
            self.assertTrue(service.read_body("1:2800").result(5).headers.is_read)
            self.assertEqual(controller._folder_id, work.id)
            self.assertEqual(window.mailbox_action_status.text(), "Moved 1 message to “Inbox” in Gmail.")
            self.assertTrue(window._mailbox_status_timer.isActive())
            window._mailbox_status_timer.setInterval(1)
            wait_for(lambda: not window.mailbox_action_status.text())
            gmail.set_read.assert_not_called()
            gmail.move.assert_not_called()
            actions.set_read.assert_called_once()
            actions.move.assert_called_once()
            window.close()

        with closing(InboxCache(root / "mail.sqlite3")) as cache:
            snapshot = cache.snapshot()
            self.assertEqual(cache.read_body("1:9000").text, f"Body {work.id} 20")
            self.assertNotIn("10020", {mail.gmail_message_id for mail in snapshot.folder_messages[work.id]})

        if os.environ.get("SIGMA_MAIL_MEASURE_SYNC"):
            print(f"2,800 Inbox + 48 Work (fixture): folders {folders_time:.3f}s, "
                  f"first readable message {first_mail_time:.3f}s, refresh {total_time:.3f}s")
