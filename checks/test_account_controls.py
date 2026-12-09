import imaplib
import os
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication, QDialogButtonBox

from sigma_mail.gmail_imap import Access, CREDENTIAL_SERVICE, CredentialStore, GmailInbox, InboxScan
from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import (
    AvailableContent,
    Draft,
    Folder,
    MailTemplate,
    MessageSummary,
    MissingContent,
    Submission,
)
from sigma_mail.widgets import MailboxWindow


class AccountControlsChecks(unittest.TestCase):
    account = "owner@example.org"
    other = "other@example.org"

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = directory / "mail.sqlite3"
        self.other_path = directory / "other.sqlite3"
        self.secrets = {self.account: "saved", self.other: "different"}
        self.vault = Mock()
        self.vault.get_password.side_effect = lambda _, account: self.secrets.get(account)
        self.vault.delete_password.side_effect = lambda _, account: self.secrets.pop(account)
        self.enterContext(patch.object(CredentialStore, "_vault", return_value=self.vault))

    def seed_account(self, path, account):
        with closing(InboxCache(path)) as cache:
            message = MessageSummary(
                "1:1", "sender@example.org", (account,), "Cached mail",
                datetime(2026, 1, 1, tzinfo=timezone.utc), False,
                gmail_message_id="101",
            )
            cache.begin_scan(account)
            cache.commit_batch(1, [(1, CachedMessage(message, "Downloaded body"))])
            cache.finish_scan(1)
            cache.save_folders((Folder("gmail:Work", "Work"),))
            cache.save_draft(Draft("draft", account, body="Offline draft"))
            sent = Draft("sent", account, body="Sent body")
            cache.save_for_send(sent, None)
            cache.begin_submission("attempt", sent, "<sent@example.org>")
            cache.record_submission("attempt", Submission("accepted", "Accepted"))
            cache.save_template(MailTemplate("template", "Reply", "Hello", "Thanks"), create=True)
            cache.change_whitelist("sender@example.org", True)
            cache.store_classification("101", True, "manual")

    def test_disconnect_stops_refresh_and_preserves_offline_data(self):
        self.seed_account(self.path, self.account)
        entered = Event()
        release = Event()
        action_started = Event()
        release_action = Event()

        def batches(*_):
            entered.set()
            release.wait(5)
            return []

        gmail = Mock()
        gmail.scan.return_value = InboxScan(1, ())
        gmail.list_folders.return_value = ()
        gmail.batches.side_effect = batches
        action_connection = Mock()

        def create(name):
            action_started.set()
            if not release_action.wait(5):
                self.fail("The active mailbox action did not finish in time.")
            return (Folder(f"gmail:{name}", name),)

        action_connection.create_folder.side_effect = create
        connect = Mock(side_effect=[nullcontext(gmail), nullcontext(action_connection), nullcontext(gmail)])
        with closing(InboxService(self.path, connect=connect)) as service:
            refresh = service.refresh(Access(self.account), lambda _: None)
            try:
                self.assertTrue(entered.wait(5))
                action = service.create_folder(self.account, "Work")
                self.assertTrue(action_started.wait(5))
                disconnected = service.disconnect()
                release.set()
                self.assertFalse(refresh.result(5).online)
                self.assertFalse(disconnected.done())
            finally:
                release.set()
                release_action.set()
            disconnected.result(5)
            self.assertTrue(action.result(5).action_confirmed)
            rejected = service.create_folder(self.account, "Work").result(5)
            self.assertFalse(rejected.online)
            gmail.create_folder.assert_not_called()
            action_connection.create_folder.assert_called_once_with("Work")
            self.assertEqual(service.read_draft("draft").result(5).body, "Offline draft")
            self.assertEqual(service.read_body("1:1").result(5).text, "Downloaded body")
            gmail.batches.side_effect = None
            gmail.batches.return_value = []
            self.assertTrue(service.refresh(Access(self.account), lambda _: None).result(5).online)
            gmail.authenticate.assert_called_with(self.account, "saved")
        self.vault.delete_password.assert_not_called()

    def test_remove_purges_profile_and_only_its_credential_after_restart(self):
        self.seed_account(self.path, self.account)
        self.seed_account(self.other_path, self.other)
        connect = Mock()
        with closing(InboxService(self.path, connect=connect)) as service:
            result = service.remove_account(self.account).result(5)
            self.assertIsNone(result)

        with closing(InboxService(self.path, connect=connect)) as reopened:
            snapshot = reopened.snapshot().result(5)
            self.assertEqual(snapshot.account, "")
            self.assertEqual((snapshot.messages, snapshot.folders, snapshot.drafts, snapshot.sent), ((), (), (), ()))
            self.assertEqual(reopened.list_templates().result(5), ())
            self.assertEqual(reopened.whitelist().result(5), ())
        with closing(InboxCache(self.path)) as cache:
            self.assertEqual(cache.search_records(), ())
            self.assertIsNone(cache.read_draft("sent"))
            self.assertEqual(cache.unreconciled_sent(), ())
            self.assertEqual(cache._db.execute("SELECT COUNT(*) FROM spam_labels").fetchone(), (0,))
        with closing(InboxCache(self.other_path)) as other_cache:
            self.assertEqual(other_cache.account, self.other)
            self.assertEqual(other_cache.read_draft("draft").body, "Offline draft")
        self.assertEqual(self.secrets, {self.other: "different"})
        self.vault.delete_password.assert_called_once_with(CREDENTIAL_SERVICE, self.account)
        connect.assert_not_called()

    def test_credential_failure_keeps_profile_available_for_retry(self):
        self.seed_account(self.path, self.account)
        self.vault.delete_password.side_effect = OSError
        with closing(InboxService(self.path)) as service:
            failure = service.remove_account(self.account).result(5)
            self.assertIn("Credential Locker", failure.reason)
            self.assertEqual(service.snapshot().result(5).account, self.account)
            self.assertEqual(service.read_draft("draft").result(5).body, "Offline draft")

    def test_removal_waits_for_classifier_to_exit(self):
        self.seed_account(self.path, self.account)
        entered = Event()
        allow_exit = Event()

        def inference(bodies, *, cancel):
            entered.set()
            self.assertTrue(cancel.wait(5))
            self.assertTrue(allow_exit.wait(5))
            return [True] * len(bodies)

        with (
            closing(InboxService(self.path)) as service,
            patch.object(InboxCache, "classify_candidates", return_value=[
                ("101", "Cached body", "sender@example.org")
            ]),
            patch("sigma_mail.inbox_service.predict", side_effect=inference),
        ):
            classification = service.classify_spam(lambda _: None)
            try:
                self.assertTrue(entered.wait(5))
                removal = service.remove_account(self.account)
                self.assertFalse(removal.done())
                self.vault.delete_password.assert_not_called()
            finally:
                allow_exit.set()
            self.assertEqual(classification.result(5), "")
            self.assertIsNone(removal.result(5))
            self.assertEqual(service.snapshot().result(5).account, "")

    def test_indicator_tracks_connection_failure_disconnect_and_removal(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        with closing(InboxCache(self.path)) as cache:
            cache.begin_scan(self.account)
        gmail = Mock()
        gmail.list_folders.return_value = ()
        gmail.scan.return_value = InboxScan(1, ())
        gmail.batches.return_value = []
        with closing(InboxService(self.path, connect=lambda: nullcontext(gmail))) as service:
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller._network_info = None
            controller.start()

            def wait_for(condition):
                until = monotonic() + 5
                while monotonic() < until:
                    app.processEvents()
                    if condition():
                        return
                    sleep(0.01)
                self.fail("The mailbox did not reach the expected state.")

            wait_for(lambda: window.demo_status.text() == f"Offline · {self.account}")
            gmail.authenticate.assert_not_called()
            controller.connect_account()
            wait_for(lambda: window.demo_status.text() == f"Gmail online · {self.account}"
                     and controller._connect.isEnabled() and controller._disconnect.isEnabled())
            gmail.scan.side_effect = OSError
            controller.refresh()
            wait_for(lambda: window.demo_status.text() == f"Offline · {self.account}"
                     and not controller._disconnect.isEnabled())
            gmail.scan.side_effect = None
            wait_for(controller._connect.isEnabled)
            controller.connect_account()
            wait_for(lambda: window.demo_status.text().startswith("Gmail online")
                     and controller._connect.isEnabled())
            controller.disconnect_account()
            self.assertTrue(window.demo_status.text().startswith("Offline"))
            wait_for(controller._connect.isEnabled)
            self.assertFalse(window.refresh_action.isEnabled())

            with patch.object(window, "confirm_account_removal", return_value=False):
                controller.remove_account()
            self.vault.delete_password.assert_not_called()
            with patch.object(window, "confirm_account_removal", return_value=True):
                controller.remove_account()
            wait_for(lambda: window.demo_status.text() == "Offline"
                     and controller._connect.isEnabled())
            self.assertFalse(controller._remove_account.isEnabled())
            window.close()

    def test_rejected_gmail_sign_in_stays_open_and_can_be_retried(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        allow_sync = Event()

        def list_folders():
            allow_sync.wait(5)
            return ()

        adapter = GmailInbox()
        adapter._session = Mock()
        adapter._session.login.side_effect = [imaplib.IMAP4.error("LOGIN failed"), None]
        gmail = Mock()
        gmail.authenticate.side_effect = adapter.authenticate
        gmail.list_folders.side_effect = list_folders
        gmail.scan.return_value = InboxScan(1, ())
        gmail.batches.return_value = []

        def wait_for(condition):
            until = monotonic() + 5
            while monotonic() < until:
                app.processEvents()
                if condition():
                    return
                sleep(0.01)
            self.fail("Gmail sign-in did not reach the expected state.")

        with closing(InboxService(self.path, connect=lambda: nullcontext(gmail))) as service:
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller._network_info = None
            controller.start()
            wait_for(controller._connect.isEnabled)
            controller.connect_account()
            dialog = controller._sign_in_dialog
            ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
            dialog.email.setText(self.account)
            dialog.remember.setChecked(True)
            ok.click()
            self.assertIn("Enter a Gmail app password", dialog.feedback.text())
            gmail.authenticate.assert_not_called()

            dialog.password.setText("wrong password")
            ok.click()
            wait_for(lambda: "Gmail rejected the sign-in" in dialog.feedback.text())
            self.assertTrue(dialog.isVisible())
            self.assertTrue(ok.isEnabled())
            self.assertEqual(dialog.email.text(), self.account)
            self.assertEqual(dialog.password.text(), "")
            self.assertTrue(dialog.remember.isChecked())
            self.vault.set_password.assert_not_called()

            try:
                dialog.password.setText("valid app password")
                ok.click()
                wait_for(lambda: controller._sign_in_dialog is None)
                self.assertTrue(controller._refreshing)
            finally:
                allow_sync.set()
            wait_for(controller._connect.isEnabled)
            self.assertTrue(window.demo_status.text().startswith("Gmail online"))
            adapter._session.login.assert_called_with(self.account, "validapppassword")
            self.vault.set_password.assert_called_once_with(
                CREDENTIAL_SERVICE, self.account, "validapppassword"
            )
            window.close()

    def test_reading_pane_shows_only_relevant_content_warnings(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        window = MailboxWindow(demo=False)
        message = MessageSummary(
            "1:1", "sender@example.org", (self.account,), "Example",
            datetime(2026, 1, 1, tzinfo=timezone.utc), False,
        )
        window.show_message(message, AvailableContent(message, "Full body"))
        self.assertEqual(window.content_state.text(), "")
        window.show_message(message, AvailableContent(message, "Excerpt", "partial"))
        self.assertIn("incomplete", window.content_state.text())
        window.show_message(message, MissingContent("Not downloaded."))
        self.assertIn("Body unavailable", window.content_state.text())
        window.deleteLater()
        app.processEvents()
