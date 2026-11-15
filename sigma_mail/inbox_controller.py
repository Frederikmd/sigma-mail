"""Present the live Inbox on the GUI thread using committed cache results."""

from concurrent.futures import Future

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLineEdit

from .gmail_imap import Access
from .inbox_cache import InboxSnapshot
from .inbox_service import InboxService
from .models import ContentResult, Folder, MessageSummary, StorageFailure
from .validation import parse_recipients
from .widgets import MailboxWindow


class InboxController(QObject):
    snapshot_ready = pyqtSignal(object)
    body_ready = pyqtSignal(int, object)
    refresh_ready = pyqtSignal(object)
    progress = pyqtSignal(str)

    def __init__(self, service: InboxService, window: MailboxWindow) -> None:
        super().__init__(window)
        self._service = service
        self._window = window
        self._account = ""
        self._messages: dict[str, MessageSummary] = {}
        self._body_request = 0
        self._refreshing = False
        self._closing = False
        self._status_after_load = ""

        self._connect = window.add_connect_action()
        self._connect.setEnabled(False)
        self._connect.triggered.connect(self.connect_account)
        window.refresh_action.triggered.connect(self.refresh)
        window.messages.itemSelectionChanged.connect(self._select_message)
        window.close_requested.connect(self._close_window)
        queued = Qt.ConnectionType.QueuedConnection
        self.snapshot_ready.connect(self._show_snapshot, queued)
        self.body_ready.connect(self._show_body, queued)
        self.refresh_ready.connect(self._refresh_finished, queued)
        self.progress.connect(self._show_progress, queued)

    def start(self) -> None:
        self._service.snapshot().add_done_callback(self.snapshot_ready.emit)

    def connect_account(self) -> None:
        if self._refreshing or self._closing:
            return
        dialog = QDialog(self._window)
        dialog.setWindowTitle("Connect to Gmail")
        form = QFormLayout(dialog)
        email = QLineEdit(self._account)
        email.setReadOnly(bool(self._account))
        password = QLineEdit()
        password.setEchoMode(QLineEdit.EchoMode.Password)
        remember = QCheckBox("Remember in Windows Credential Locker")
        form.addRow("Gmail test account", email)
        form.addRow("Gmail app password", password)
        form.addRow(remember)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if self._account:
            password.setFocus()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        address = email.text().strip().lower()
        secret = password.text().replace(" ", "")
        save = remember.isChecked()
        password.clear()
        dialog.deleteLater()
        if not accepted:
            return
        try:
            valid = parse_recipients(address) == (address,)
        except ValueError:
            valid = False
        if not valid or not secret or not secret.isascii() or not secret.isalnum():
            self._window.show_action_status("Enter a Gmail address and app password.")
            return
        self._start_refresh(Access(address, secret, save))

    def refresh(self) -> None:
        if self._account:
            self._start_refresh(Access(self._account))

    def _start_refresh(self, access: Access) -> None:
        if self._refreshing or self._closing:
            return
        self._refreshing = True
        self._connect.setEnabled(False)
        self._window.refresh_action.setEnabled(False)
        self._window.demo_status.setText("Gmail Inbox · Refresh in progress")
        self._window.show_action_status("Connecting to Gmail…")
        future = self._service.refresh(access, self.progress.emit)
        future.add_done_callback(self.refresh_ready.emit)

    def _show_progress(self, message: str) -> None:
        if not self._closing:
            self._window.show_action_status(message)

    def _refresh_finished(self, future: Future[str]) -> None:
        self._refreshing = False
        if self._closing:
            self._window.close()
            return
        try:
            self._status_after_load = future.result()
        except Exception:
            self._status_after_load = "Inbox refresh could not finish."
        self.start()

    def _show_snapshot(self, future: Future[InboxSnapshot]) -> None:
        if self._closing:
            return
        try:
            snapshot = future.result()
        except Exception:
            self._window.demo_status.setText("Could not open the local Inbox cache.")
            self._window.show_action_status("Check the cache path and restart Σ Mail.")
            return
        self._account = snapshot.account
        account = f" · {self._account}" if self._account else ""
        self._window.demo_status.setText(
            f"Offline cache{account} · Manual Gmail refresh"
        )
        messages = snapshot.messages
        selected = self._window.messages.selectedItems()
        selected_id = (
            selected[0].data(0, Qt.ItemDataRole.UserRole) if selected else None
        )
        self._messages = {message.id: message for message in messages}
        counts = {"inbox": (len(messages), sum(not mail.is_read for mail in messages))}
        self._window.show_folders((Folder("inbox", "Inbox"),), counts)
        self._window.select_folder("inbox")
        self._window.show_messages(messages, folder_selected=True)
        self._window.show_no_selection()
        if selected_id in self._messages:
            self._window.select_message(selected_id)
        self._connect.setEnabled(True)
        self._window.refresh_action.setEnabled(bool(self._account))
        if self._status_after_load:
            self._window.show_action_status(self._status_after_load)
        elif not self._account:
            self._window.show_action_status("Connect to Gmail to download your Inbox.")

    def _select_message(self) -> None:
        self._body_request += 1
        request = self._body_request
        items = self._window.messages.selectedItems()
        if not items or self._closing:
            self._window.show_no_selection()
            return
        message_id = items[0].data(0, Qt.ItemDataRole.UserRole)
        message = self._messages.get(message_id)
        if message is None:
            return
        self._window.show_message(message, None)
        future = self._service.read_body(message_id)
        future.add_done_callback(lambda result: self.body_ready.emit(request, result))

    def _show_body(self, request: int, future: Future[ContentResult]) -> None:
        if self._closing or request != self._body_request:
            return
        item = self._window.messages.selectedItems()[0]
        message = self._messages[item.data(0, Qt.ItemDataRole.UserRole)]
        try:
            result = future.result()
        except Exception:
            result = StorageFailure("Could not read the message from the local cache.")
        self._window.show_message(message, result)

    def _close_window(self, event: QCloseEvent) -> None:
        self._closing = True
        if self._refreshing:
            self._service.cancel()
            self._window.show_action_status("Closing after the current IMAP operation…")
            event.ignore()
        else:
            event.accept()
