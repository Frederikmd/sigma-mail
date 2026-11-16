"""Present the live Inbox on the GUI thread using committed cache results."""

from concurrent.futures import Future
from typing import Literal

from PyQt6.QtCore import QObject, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLineEdit

from .composer import ComposerWindow
from .composer_controller import prepare_draft
from .gmail_imap import Access
from .gmail_smtp import UNCERTAIN_MESSAGE
from .inbox_cache import InboxSnapshot
from .inbox_service import InboxService
from .local_draft_controller import LocalDraftController
from .models import (
    AvailableContent,
    ContentResult,
    Draft,
    Folder,
    MessageSummary,
    MissingContent,
    StorageFailure,
)
from .validation import parse_recipients
from .widgets import MailboxWindow


class InboxController(QObject):
    snapshot_ready = pyqtSignal(object)
    body_ready = pyqtSignal(int, object)
    draft_ready = pyqtSignal(int, object)
    refresh_ready = pyqtSignal(object)
    progress = pyqtSignal(str)

    def __init__(self, service: InboxService, window: MailboxWindow) -> None:
        super().__init__(window)
        self._service = service
        self._window = window
        self._account = ""
        self._snapshot = InboxSnapshot("", ())
        self._folder_id = "inbox"
        self._messages: dict[str, MessageSummary] = {}
        self._editors: dict[str, LocalDraftController] = {}
        self._selected_draft: Draft | None = None
        self._selected_content: AvailableContent | None = None
        self._waiting_for_editor: str | None = None
        self._body_request = 0
        self._refreshing = False
        self._closing = False
        self._status_after_load = ""

        self._connect = window.add_connect_action()
        self._connect.setEnabled(False)
        self._connect.triggered.connect(self.connect_account)
        window.refresh_action.triggered.connect(self.refresh)
        window.new_requested.connect(self.new_draft)
        window.edit_draft_requested.connect(self.open_selected_draft)
        window.reply_requested.connect(lambda: self._compose_from_selection("reply"))
        window.forward_requested.connect(
            lambda: self._compose_from_selection("forward")
        )
        window.folder_selected.connect(self._select_folder)
        window.messages.itemSelectionChanged.connect(self._select_message)
        window.close_requested.connect(self._close_window)
        queued = Qt.ConnectionType.QueuedConnection
        self.snapshot_ready.connect(self._show_snapshot, queued)
        self.body_ready.connect(self._show_body, queued)
        self.draft_ready.connect(self._show_draft, queued)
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
        self._snapshot = snapshot
        self._render_folders()
        self._window.new_action.setEnabled(True)
        if self._refreshing:
            return
        account = f" · {self._account}" if self._account else ""
        self._window.demo_status.setText(
            f"Offline cache{account} · Manual Gmail refresh"
        )
        self._connect.setEnabled(True)
        self._window.refresh_action.setEnabled(bool(self._account))
        if self._status_after_load:
            self._window.show_action_status(self._status_after_load)
            self._status_after_load = ""
        elif not self._account:
            self._window.show_action_status("Connect to Gmail to download your Inbox.")

    def _render_folders(self) -> None:
        messages = self._snapshot.messages
        drafts = self._snapshot.drafts
        sent = self._snapshot.sent
        counts = {
            "inbox": (len(messages), sum(not mail.is_read for mail in messages)),
            "drafts": (len(drafts), 0),
            "sent": (len(sent), 0),
        }
        with QSignalBlocker(self._window.folders):
            self._window.show_folders(
                (
                    Folder("inbox", "Inbox"),
                    Folder("drafts", "Drafts", role="drafts"),
                    Folder("sent", "Sent (local)", role="sent"),
                ),
                counts,
            )
            self._window.select_folder(self._folder_id)
        self._render_messages(keep_selection=True)

    def _select_folder(self, folder_id: str | None) -> None:
        if folder_id in ("inbox", "drafts", "sent"):
            self._folder_id = folder_id
            self._render_messages(keep_selection=False)

    def _render_messages(self, *, keep_selection: bool) -> None:
        messages = self._snapshot.messages
        if self._folder_id == "drafts":
            messages = self._snapshot.drafts
        elif self._folder_id == "sent":
            messages = self._snapshot.sent
        selected = self._window.messages.selectedItems()
        selected_id = (
            selected[0].data(0, Qt.ItemDataRole.UserRole)
            if keep_selection and selected
            else None
        )
        self._messages = {message.id: message for message in messages}
        self._window.show_messages(messages, folder_selected=True)
        self._window.show_no_selection()
        if selected_id in self._messages:
            self._window.select_message(selected_id)

    def _select_message(self) -> None:
        self._body_request += 1
        request = self._body_request
        self._selected_draft = None
        self._selected_content = None
        items = self._window.messages.selectedItems()
        if not items or self._closing:
            self._window.show_no_selection()
            return
        message_id = items[0].data(0, Qt.ItemDataRole.UserRole)
        message = self._messages.get(message_id)
        if message is None:
            return
        self._window.show_message(message, None)
        if message.is_draft or self._folder_id == "sent":
            self._window.edit_draft_action.setEnabled(False)
            future = self._service.read_draft(message_id)
            future.add_done_callback(
                lambda result: self.draft_ready.emit(request, result)
            )
            return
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
        if isinstance(result, AvailableContent):
            self._selected_content = result
        self._window.show_message(message, result)

    def _show_draft(
        self, request: int, future: Future[Draft | None | StorageFailure]
    ) -> None:
        if self._closing or request != self._body_request:
            return
        item = self._window.messages.selectedItems()[0]
        summary = self._messages[item.data(0, Qt.ItemDataRole.UserRole)]
        try:
            draft = future.result()
        except Exception:
            draft = StorageFailure("Could not read the draft from local storage.")
        if isinstance(draft, Draft):
            if summary.is_draft:
                self._selected_draft = draft
            content = AvailableContent(summary, draft.body)
            if not summary.is_draft:
                self._selected_content = content
            self._window.show_message(summary, content)
            if summary.submission_locked:
                self._window.content_state.setText(UNCERTAIN_MESSAGE)
            elif self._folder_id == "sent":
                self._window.content_state.setText("Gmail accepted the submission.")
            return
        result = draft or MissingContent("The draft is missing from local storage.")
        self._window.show_message(summary, result)
        self._window.edit_draft_action.setEnabled(False)

    def new_draft(self) -> None:
        self._open_editor(prepare_draft(self._account), saved=False)

    def _compose_from_selection(self, mode: Literal["reply", "forward"]) -> None:
        content = self._selected_content
        if content is None or content.completeness != "complete":
            return
        if mode == "reply" and not (content.headers.reply_to or content.headers.sender):
            return
        self._open_editor(prepare_draft(self._account, mode, content), saved=False)

    def open_selected_draft(self) -> None:
        if self._selected_draft is not None:
            summary = self._messages[self._selected_draft.id]
            self._open_editor(
                self._selected_draft, saved=True, blocked=summary.submission_locked
            )

    def _open_editor(self, draft: Draft, *, saved: bool, blocked: bool = False) -> None:
        editor = self._editors.get(draft.id)
        if editor is not None:
            editor.window.raise_()
            editor.window.activateWindow()
            return
        window = ComposerWindow(self._window, demo=False)
        editor = LocalDraftController(
            self._service, window, draft, saved=saved, blocked=blocked
        )
        self._editors[draft.id] = editor
        editor.saved.connect(self.start)
        editor.close_aborted.connect(lambda: self._abort_waiting_for_editor(draft.id))
        window.closed.connect(lambda: self._editor_closed(draft.id))
        window.show()
        window.to_field.setFocus()

    def _abort_waiting_for_editor(self, draft_id: str) -> None:
        if self._waiting_for_editor == draft_id:
            self._waiting_for_editor = None

    def _editor_closed(self, draft_id: str) -> None:
        self._editors.pop(draft_id)
        if self._waiting_for_editor == draft_id:
            self._waiting_for_editor = None
            QTimer.singleShot(0, self._window.close)

    def _close_window(self, event: QCloseEvent) -> None:
        self._waiting_for_editor = None
        for draft_id, editor in tuple(self._editors.items()):
            if not editor.window.close():
                if editor.close_pending:
                    self._waiting_for_editor = draft_id
                event.ignore()
                return
        self._closing = True
        if self._refreshing:
            self._service.cancel()
            self._window.show_action_status("Closing after the current IMAP operation…")
            event.ignore()
        else:
            event.accept()
