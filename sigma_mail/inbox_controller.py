"""Present the Gmail mailbox on the GUI thread using committed cache results."""

from concurrent.futures import Future
from typing import Literal

from PyQt6.QtCore import QObject, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtNetwork import QNetworkInformation
from PyQt6.QtWidgets import QDialog

from .action_trace import ActionTrace, begin_action
from .composer import ComposerWindow
from .composer_controller import prepare_draft
from .gmail_imap import Access
from .gmail_sign_in_dialog import GmailSignInDialog
from .gmail_smtp import UNCERTAIN_MESSAGE
from .inbox_cache import PENDING_BODY, InboxSnapshot, remote_folder_id
from .inbox_service import InboxService, MailboxResult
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
from .template_controller import TemplateController
from .search_worker import SearchOutcome
from .validation import recipient_keys
from .whitelist_dialog import WhitelistDialog
from .widgets import MailboxWindow


class InboxController(QObject):
    snapshot_ready = pyqtSignal(int, object, bool)
    body_ready = pyqtSignal(int, object)
    draft_ready = pyqtSignal(int, object)
    draft_deleted = pyqtSignal(object)
    refresh_ready = pyqtSignal(object)
    mailbox_action_ready = pyqtSignal(object)
    sent_reconciled = pyqtSignal()
    sign_in_authenticated = pyqtSignal()
    sync_reconnecting = pyqtSignal()
    folders_ready = pyqtSignal()
    cache_batch_committed = pyqtSignal()
    progress = pyqtSignal(str)
    spam_progress = pyqtSignal(str)
    classification_ready = pyqtSignal(object)
    search_ready = pyqtSignal(int, object)
    spam_ready = pyqtSignal(object)
    whitelist_ready = pyqtSignal(object)
    account_action_ready = pyqtSignal(object)
    _inbox = Folder("inbox", "Inbox")

    def __init__(self, service: InboxService, window: MailboxWindow) -> None:
        super().__init__(window)
        self._service = service
        self._window = window
        self._templates = TemplateController(service, window)
        self._account = ""
        self._snapshot = InboxSnapshot("", ())
        self._snapshot_generation = 0
        self._mailbox_trace: ActionTrace | None = None
        self._snapshot_trace: ActionTrace | None = None
        self._folder_id = "inbox"
        self._messages: dict[str, MessageSummary] = {}
        self._editors: dict[str, LocalDraftController] = {}
        self._selected_draft: Draft | None = None
        self._deleting_draft_id: str | None = None
        self._open_draft_on_load = False
        self._selected_content: AvailableContent | None = None
        self._waiting_for_editor: str | None = None
        self._body_request = 0
        self._priority_read_id: str | None = None
        self._refreshing = False
        self._mutating = False
        self._syncing = False
        self._sync_classification_failed = False
        self._initial_snapshot = True
        self._online = False
        self._manually_disconnected = False
        self._account_action: Literal["disconnect", "remove"] | None = None
        self._closing = False
        self._status_after_load = ""
        self._try_saved_sign_in = False
        self._prompt_after_load = False
        self._sign_in_dialog: GmailSignInDialog | None = None
        self._classifying = False
        self._classify_again = False
        self._progress_snapshot_timer = QTimer(self)
        self._progress_snapshot_timer.setSingleShot(True)
        self._progress_snapshot_timer.setInterval(750)
        self._progress_snapshot_timer.timeout.connect(self._load_progress_snapshot)
        self._whitelist_addresses: tuple[str, ...] | None = None
        self._whitelist_dialog: WhitelistDialog | None = None
        self._whitelist_busy = False
        self._whitelist_change: tuple[str, bool] | None = None
        self._search_request = 0
        self._search_running = False
        self._search_view: tuple[str, SearchOutcome] | None = None
        QNetworkInformation.loadDefaultBackend()
        self._network_info = QNetworkInformation.instance()
        if self._network_info is not None:
            self._network_info.reachabilityChanged.connect(self._reachability_changed)

        self._connect = window.add_connect_action()
        self._disconnect, self._remove_account = window.add_account_actions()
        self._disconnect.triggered.connect(self.disconnect_account)
        self._remove_account.triggered.connect(self.remove_account)
        window.add_whitelist_action().triggered.connect(self.manage_whitelist)
        window.whitelist_sender_button.clicked.connect(self.whitelist_selected_sender)
        window.mark_spam_action.triggered.connect(lambda: self.correct_spam(True))
        window.mark_not_spam_action.triggered.connect(lambda: self.correct_spam(False))
        self.spam_ready.connect(self._spam_finished, Qt.ConnectionType.QueuedConnection)
        self.whitelist_ready.connect(
            self._whitelist_finished, Qt.ConnectionType.QueuedConnection
        )
        self._connect.setEnabled(False)
        self._connect.triggered.connect(self.connect_account)
        window.refresh_action.triggered.connect(self.refresh)
        window.new_folder_requested.connect(self.new_folder)
        window.move_requested.connect(self.move_selected)
        window.set_read_requested.connect(self.set_selected_read)
        window.delete_requested.connect(self.trash_selected)
        window.new_requested.connect(self.new_draft)
        window.manage_templates_action.triggered.connect(
            lambda: self._templates.manage(window)
        )
        window.edit_draft_requested.connect(self.open_selected_draft)
        window.delete_draft_requested.connect(self.delete_selected_draft)
        window.reply_requested.connect(lambda: self._compose_from_selection("reply"))
        window.forward_requested.connect(
            lambda: self._compose_from_selection("forward")
        )
        window.folder_selected.connect(self._select_folder)
        window.messages.itemSelectionChanged.connect(self._select_message)
        window.close_requested.connect(self._close_window)
        window.search_requested.connect(self.search)
        window.clear_search_requested.connect(self.clear_search)
        window.cancel_search_requested.connect(self.cancel_search)
        queued = Qt.ConnectionType.QueuedConnection
        self.snapshot_ready.connect(self._show_snapshot, queued)
        self.body_ready.connect(self._show_body, queued)
        self.draft_ready.connect(self._show_draft, queued)
        self.draft_deleted.connect(self._draft_deletion_finished, queued)
        self.refresh_ready.connect(self._refresh_finished, queued)
        self.mailbox_action_ready.connect(self._mailbox_action_finished, queued)
        self.sent_reconciled.connect(self.start, queued)
        self.sign_in_authenticated.connect(self._sign_in_succeeded, queued)
        self.sync_reconnecting.connect(self._sync_reconnecting, queued)
        self.cache_batch_committed.connect(self._cache_batch_committed, queued)
        self.folders_ready.connect(self._folders_discovered, queued)
        self.progress.connect(self._show_progress, queued)
        self.spam_progress.connect(self._show_spam_progress, queued)
        self.classification_ready.connect(self._classification_finished, queued)
        self.search_ready.connect(self._search_finished, queued)
        self.account_action_ready.connect(self._account_action_finished, queued)
        self._update_account_actions()
        self._update_folder_actions()
        self._load_whitelist()

    def start(self, *, progressive: bool = False) -> None:
        generation = self._snapshot_generation
        self._service.snapshot().add_done_callback(
            lambda future: self.snapshot_ready.emit(generation, future, progressive)
        )

    def correct_spam(self, spam: bool) -> None:
        for message in self._selected_incoming_messages():
            self._service.correct_spam(message, spam).add_done_callback(
                self.spam_ready.emit
            )

    def _selected_incoming_messages(self) -> tuple[MessageSummary, ...]:
        if self._closing:
            return ()
        if self._search_view is None and self._folder_id == "sent":
            return ()
        local_sent = self._search_view[1].local_sent_ids if self._search_view else ()
        selected = []
        for message_id in self._selected_ids():
            message = self._messages.get(message_id)
            source = self._mail_folder(remote_folder_id(message_id))
            if (
                message is not None
                and not message.is_draft
                and message_id not in local_sent
                and (source is None or source.role != "sent")
            ):
                selected.append(message)
        return tuple(selected)

    def _spam_finished(self, future) -> None:
        if self._closing:
            return
        try:
            future.result()
        except Exception:
            self._window.show_action_status("Could not update local spam settings.")
            return
        self._window.show_action_status("Local spam settings saved.")
        self.start()

    def manage_whitelist(self) -> None:
        if self._closing or self._whitelist_dialog is not None:
            return
        dialog = WhitelistDialog(self._window)
        self._whitelist_dialog = dialog
        dialog.add_requested.connect(
            lambda address: self._change_whitelist(address, True)
        )
        dialog.remove_requested.connect(
            lambda address: self._change_whitelist(address, False)
        )
        dialog.finished.connect(self._whitelist_closed)
        dialog.show_addresses(self._whitelist_addresses)
        if self._whitelist_addresses is None and not self._whitelist_busy:
            self._load_whitelist()
        self._update_whitelist_controls()
        dialog.open()

    def _whitelist_closed(self) -> None:
        dialog = self._whitelist_dialog
        self._whitelist_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def _load_whitelist(self) -> None:
        self._whitelist_busy = True
        self._service.whitelist().add_done_callback(self.whitelist_ready.emit)

    def _selected_sender(self) -> str | None:
        if len(self._selected_ids()) != 1:
            return None
        messages = self._selected_incoming_messages()
        if len(messages) != 1:
            return None
        try:
            addresses = recipient_keys(messages[0].sender)
        except ValueError:
            return None
        return addresses[0] if len(addresses) == 1 else None

    def whitelist_selected_sender(self) -> None:
        address = self._selected_sender()
        if address is not None:
            self._change_whitelist(address, True)

    def _update_whitelist_controls(self) -> None:
        address = self._selected_sender()
        loaded = self._whitelist_addresses is not None
        already_added = address in (self._whitelist_addresses or ())
        self._window.set_sender_whitelist_state(
            can_add=address is not None
            and loaded
            and not already_added
            and not self._whitelist_busy,
            already_added=already_added,
        )
        if self._whitelist_dialog is not None:
            self._whitelist_dialog.set_busy(self._whitelist_busy, loaded=loaded)

    def _show_whitelist_feedback(self, message: str) -> None:
        self._window.show_action_status(message)
        if self._whitelist_dialog is not None:
            self._whitelist_dialog.status.setText(message)

    def _change_whitelist(self, value: str, add: bool) -> None:
        if self._closing or self._whitelist_busy or self._whitelist_addresses is None:
            return
        try:
            addresses = recipient_keys(value)
        except ValueError as error:
            self._show_whitelist_feedback(str(error))
            return
        if len(addresses) != 1:
            self._show_whitelist_feedback("Enter one complete email address.")
            return
        address = addresses[0]
        if add and address in self._whitelist_addresses:
            self._show_whitelist_feedback(f"{address} is already whitelisted.")
            return
        self._whitelist_busy = True
        self._whitelist_change = (address, add)
        self._update_whitelist_controls()
        self._service.change_whitelist(address, add).add_done_callback(
            self.whitelist_ready.emit
        )

    def _whitelist_finished(self, future: Future[tuple[str, ...]]) -> None:
        self._whitelist_busy = False
        change = self._whitelist_change
        self._whitelist_change = None
        if self._closing:
            return
        try:
            self._whitelist_addresses = future.result()
        except Exception:
            action = "update" if change is not None else "load"
            self._show_whitelist_feedback(f"Could not {action} the sender whitelist.")
        else:
            dialog = self._whitelist_dialog
            if dialog is not None:
                dialog.show_addresses(self._whitelist_addresses)
            if change is not None:
                address, add = change
                if add and dialog is not None:
                    dialog.address_field.clear()
                message = (
                    f"Added {address} to the sender whitelist."
                    if add
                    else f"Removed {address} from the sender whitelist."
                )
                self._show_whitelist_feedback(message)
                self.start()
        self._update_whitelist_controls()

    def connect_account(self) -> None:
        if self._refreshing or self._mutating or self._closing or self._account_action or self._sign_in_dialog:
            return
        if self._account:
            self._start_refresh(
                Access(self._account), try_saved_sign_in=True, include_custom_folders=True
            )
        else:
            self._prompt_for_app_password()

    def disconnect_account(self) -> None:
        if self._account_action or self._closing or not (self._online or self._refreshing or self._mutating):
            return
        self._begin_account_action("disconnect", "Disconnecting from Gmail…")
        self._service.disconnect().add_done_callback(self.account_action_ready.emit)

    def remove_account(self) -> None:
        if self._account_action or self._closing or not self._account:
            return
        if not self._window.confirm_account_removal(self._account):
            return
        self._begin_account_action("remove", "Removing account from this device…")
        self._invalidate_search()
        self._window.setEnabled(False)
        for editor in self._editors.values():
            editor.window.setEnabled(False)
        self._service.remove_account(self._account).add_done_callback(
            self.account_action_ready.emit
        )

    def _begin_account_action(
        self, action: Literal["disconnect", "remove"], status: str
    ) -> None:
        self._snapshot_generation += 1
        self._account_action = action
        self._online = False
        self._manually_disconnected = True
        self._try_saved_sign_in = False
        self._prompt_after_load = False
        self._status_after_load = ""
        self._window.show_mailbox_action_status("")
        self._window.show_action_status(status)
        self._update_connection_status()
        self._update_account_actions()
        self._update_folder_actions()

    def _account_action_finished(self, future: Future) -> None:
        action = self._account_action
        if action is None:
            return
        try:
            failure = future.result()
        except Exception:
            failure = StorageFailure("The account operation could not finish. Try again.")
        self._account_action = None
        self._refreshing = False
        self._mutating = False
        was_syncing = self._syncing
        self._syncing = False
        if action == "remove":
            self._window.setEnabled(True)
            if failure is None:
                for editor in tuple(self._editors.values()):
                    editor.discard_for_account_removal()
                self._templates.reset()
                self._discard_search()
                self._account = ""
                self._snapshot = InboxSnapshot("", ())
                self._folder_id = "inbox"
                self._whitelist_addresses = ()
                self._window.show_spam_status("")
                self._render_folders()
            else:
                for editor in self._editors.values():
                    editor.window.setEnabled(True)
        if failure is not None:
            self._status_after_load = failure.reason
        elif action == "disconnect":
            self._status_after_load = "Disconnected from Gmail. Local data is still available."
        else:
            self._status_after_load = "Account removed from this device."
        self._update_connection_status()
        if action == "disconnect" and was_syncing and not self._sync_classification_failed:
            self._start_classification()
        self.start()

    def _prompt_for_app_password(self, feedback: str = "") -> None:
        if self._refreshing or self._mutating or self._closing or self._account_action or self._sign_in_dialog:
            return
        dialog = GmailSignInDialog(self._account, self._window)
        self._sign_in_dialog = dialog
        dialog.sign_in_requested.connect(self._submit_sign_in)
        dialog.finished.connect(self._sign_in_closed)
        if feedback:
            dialog.show_failure(feedback)
        dialog.open()

    def _submit_sign_in(self, access: Access) -> None:
        self._start_refresh(access, include_custom_folders=True)

    def _sign_in_succeeded(self) -> None:
        if not self._syncing or self._closing or self._account_action:
            return
        self._online = not self._network_unavailable()
        self._update_connection_status()
        self._update_folder_actions()
        if self._sign_in_dialog is not None:
            self._sign_in_dialog.accept()

    def _sync_reconnecting(self) -> None:
        if self._syncing and not self._closing and not self._account_action:
            self._online = False
            self._priority_read_id = None
            self._update_connection_status()
            self._update_folder_actions()

    def _sign_in_closed(self, result: int) -> None:
        dialog = self._sign_in_dialog
        self._sign_in_dialog = None
        if dialog is not None:
            dialog.deleteLater()
        if result == QDialog.DialogCode.Rejected and self._refreshing:
            self.disconnect_account()

    def refresh(self) -> None:
        if self._account and not self._manually_disconnected:
            folder = self._mail_folder(self._folder_id) or self._inbox
            self._start_refresh(Access(self._account), folder.id, include_sent=True)

    def _start_refresh(
        self,
        access: Access,
        folder_id: str = "inbox",
        *,
        try_saved_sign_in: bool = False,
        include_sent: bool = False,
        include_custom_folders: bool = False,
    ) -> None:
        if self._refreshing or self._mutating or self._closing or self._account_action:
            return
        self._manually_disconnected = False
        self._try_saved_sign_in = try_saved_sign_in
        self._syncing = True
        self._sync_classification_failed = False
        self._priority_read_id = None
        self._begin_operation("Connecting to Gmail…")
        future = self._service.refresh(
            access,
            self.progress.emit,
            folder_id,
            include_sent=include_sent,
            include_custom_folders=include_custom_folders,
            on_authenticated=self.sign_in_authenticated.emit,
            on_cache_updated=self.cache_batch_committed.emit,
            on_reconnecting=self.sync_reconnecting.emit,
            on_folders_ready=self.folders_ready.emit,
        )
        future.add_done_callback(self.refresh_ready.emit)

    def _begin_operation(self, status: str) -> None:
        self._refreshing = True
        self._connect.setEnabled(False)
        self._window.refresh_action.setEnabled(False)
        self._window.show_mailbox_action_status("")
        self._window.show_action_status(status)
        self._update_account_actions()
        self._update_folder_actions()

    def _begin_mailbox_action(self, status: str, trace: ActionTrace | None) -> None:
        self._mailbox_trace = trace
        self._mutating = True
        self._connect.setEnabled(False)
        self._window.refresh_action.setEnabled(False)
        self._window.show_mailbox_action_status(status)
        self._update_account_actions()
        self._update_folder_actions()

    def _mailbox_action_finished(self, future: Future[MailboxResult]) -> None:
        trace = self._mailbox_trace
        self._mailbox_trace = None
        if trace is not None:
            trace.mark("ui_result")
        self._mutating = False
        if self._account_action:
            return
        if self._closing:
            self._window.close()
            return
        try:
            result = future.result()
        except Exception:
            result = MailboxResult("Gmail action could not finish. Check Gmail before trying again.", online=False)
        if not self._syncing:
            self._online = result.online and not self._network_unavailable()
        self._snapshot_generation += 1
        self._snapshot_trace = trace
        self._window.show_mailbox_action_status(result.message, briefly=result.action_confirmed)
        self.start()

    def _network_unavailable(self) -> bool:
        return self._network_info is not None and self._network_info.reachability() in (
            QNetworkInformation.Reachability.Disconnected,
            QNetworkInformation.Reachability.Local,
            QNetworkInformation.Reachability.Site,
        )

    def _reachability_changed(self) -> None:
        if self._online and self._network_unavailable():
            self._online = False
            if not self._closing:
                self._render_folders()
        self._update_connection_status()
        self._update_account_actions()
        self._update_folder_actions()

    def _update_connection_status(self) -> None:
        self._window.show_connection(self._online, self._account)
        for editor in self._editors.values():
            editor.set_online(self._online)

    def _update_account_actions(self) -> None:
        available = not (self._account_action or self._closing)
        self._disconnect.setEnabled(available and (self._online or self._refreshing or self._mutating))
        self._remove_account.setEnabled(available and bool(self._account))
        if not available:
            self._connect.setEnabled(False)
            self._window.refresh_action.setEnabled(False)

    def _mail_folder(self, folder_id: str) -> Folder | None:
        if folder_id == self._inbox.id:
            return self._inbox
        return next(
            (folder for folder in self._snapshot.folders if folder.id == folder_id),
            None,
        )

    def _move_destinations(
        self, selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...]
    ) -> tuple[Folder, ...]:
        sources = {source.id for source, _ in selection}
        return tuple(
            folder
            for folder in (self._inbox, *self._snapshot.folders)
            if folder.role == "mail"
            and folder.provider_present
            and folder.id not in sources
        )

    def _selected_ids(self) -> tuple[str, ...]:
        return tuple(
            item.data(0, Qt.ItemDataRole.UserRole)
            for item in self._window.messages.selectedItems()
        )

    def _folder_actions_available(self) -> bool:
        return (
            self._online
            and not self._network_unavailable()
            and not self._mutating
            and not self._account_action
            and not self._status_after_load
            and not self._closing
            and bool(self._account)
        )

    def _mutable_selection(
        self,
    ) -> tuple[tuple[Folder, tuple[MessageSummary, ...]], ...]:
        if (
            self._search_view is not None
            or self._folder_id in ("drafts", "sent")
            or not self._folder_actions_available()
        ):
            return ()
        groups: dict[Folder, list[MessageSummary]] = {}
        for message_id in self._selected_ids():
            message = self._messages[message_id]
            source = self._mail_folder(remote_folder_id(message.id))
            if (
                source is None
                or not source.provider_present
                or not message.provider_present
            ):
                return ()
            groups.setdefault(source, []).append(message)
        return tuple((source, tuple(messages)) for source, messages in groups.items())

    @staticmethod
    def _can_move(
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
    ) -> bool:
        return bool(selection) and all(
            source.role in ("mail", "junk") for source, _ in selection
        )

    def _trash_available(self) -> bool:
        return (
            sum(
                folder.role == "trash" and folder.provider_present
                for folder in self._snapshot.folders
            )
            == 1
        )

    def _update_folder_actions(self) -> None:
        available = self._folder_actions_available()
        selection = self._mutable_selection()
        from_mail = self._can_move(selection)
        messages = tuple(mail for _, group in selection for mail in group)
        trash_available = self._trash_available()
        self._window.new_folder_action.setEnabled(available)
        self._window.move_action.setEnabled(
            from_mail and bool(self._move_destinations(selection))
        )
        self._window.delete_action.setEnabled(from_mail and trash_available)
        self._window.mark_read_action.setEnabled(
            any(not mail.is_read for mail in messages)
        )
        self._window.mark_unread_action.setEnabled(
            any(mail.is_read for mail in messages)
        )
        self._window.new_folder_action.setToolTip(
            "Create a folder in Gmail."
            if available
            else "New folder requires Gmail online."
        )
        self._window.move_action.setToolTip(
            "Move the selected messages to another Gmail folder."
            if available
            else "Move requires Gmail online."
        )
        offline_hint = "Changing read status requires Gmail online."
        self._window.mark_read_action.setToolTip(
            "Mark the selected messages as read." if available else offline_hint
        )
        self._window.mark_unread_action.setToolTip(
            "Mark the selected messages as unread." if available else offline_hint
        )
        trash_hint = "Move the selected messages to Gmail Trash."
        if not available:
            trash_hint = "Moving to Trash requires Gmail online."
        elif not trash_available:
            trash_hint = "Gmail did not identify a single Trash folder."
        self._window.delete_action.setToolTip(trash_hint)

    def new_folder(self) -> None:
        trace = begin_action("create_folder")
        if not self._folder_actions_available():
            return
        name = self._window.prompt_folder_name()
        if name is None or not self._folder_actions_available():
            return
        self._begin_mailbox_action("Creating a Gmail folder…", trace)
        self._service.create_folder(self._account, name.strip(), trace=trace).add_done_callback(
            self.mailbox_action_ready.emit
        )

    def move_selected(self) -> None:
        trace = begin_action("move")
        selection = self._mutable_selection()
        destinations = self._move_destinations(selection)
        if not self._can_move(selection) or not destinations:
            return
        folder_id = self._window.choose_move_destination(destinations, None)
        destination = next(
            (folder for folder in destinations if folder.id == folder_id), None
        )
        if (
            destination is None
            or selection != self._mutable_selection()
            or destination not in self._move_destinations(selection)
        ):
            return
        self._begin_move(selection, destination, trace)

    def set_selected_read(self, is_read: bool) -> None:
        trace = begin_action("mark_read" if is_read else "mark_unread")
        selection = self._mutable_selection()
        if not selection or all(
            mail.is_read == is_read for _, messages in selection for mail in messages
        ):
            return
        desired = "read" if is_read else "unread"
        self._begin_mailbox_action(f"Marking messages as {desired} in Gmail…", trace)
        self._service.set_read_selection(
            self._account, selection, is_read, trace=trace
        ).add_done_callback(self.mailbox_action_ready.emit)

    def trash_selected(self) -> None:
        trace = begin_action("trash")
        selection = self._mutable_selection()
        if not self._can_move(selection) or not self._trash_available():
            return
        self._begin_move(selection, None, trace)

    def _begin_move(
        self,
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        destination: Folder | None,
        trace: ActionTrace | None,
    ) -> None:
        messages = tuple(mail for _, group in selection for mail in group)
        if len(messages) == 1:
            subject = " ".join(messages[0].subject.split()) or "(No subject)"
            if len(subject) > 80:
                subject = subject[:79].rstrip() + "…"
            target = f"“{subject}”"
        else:
            target = f"{len(messages)} messages"
        folder_name = "Gmail Trash" if destination is None else f"“{destination.name}” in Gmail"
        self._begin_mailbox_action(f"Moving {target} to {folder_name}…", trace)
        self._service.move_selection(
            self._account, selection, destination, trace=trace,
        ).add_done_callback(self.mailbox_action_ready.emit)

    def _show_progress(self, message: str) -> None:
        if not self._closing and not self._account_action:
            self._window.show_action_status(message)

    def _cache_batch_committed(self) -> None:
        if self._closing or self._account_action or not self._syncing:
            return
        if not self._sync_classification_failed:
            self._start_classification()
        self._queue_progress_snapshot()

    def _folders_discovered(self) -> None:
        if self._syncing and not self._closing and not self._account_action:
            folder = self._mail_folder(self._folder_id)
            if folder is not None and folder.id != self._inbox.id:
                self._service.prioritize_folder(folder.id)
            self.start(progressive=True)

    def _queue_progress_snapshot(self) -> None:
        if not self._progress_snapshot_timer.isActive():
            self._progress_snapshot_timer.start()

    def _load_progress_snapshot(self) -> None:
        if not self._closing and not self._account_action:
            self.start(progressive=True)

    def _start_classification(self) -> None:
        if self._classifying:
            self._classify_again = True
            return
        self._classifying = True
        self._service.classify_spam(self.spam_progress.emit).add_done_callback(
            self.classification_ready.emit
        )

    def _show_spam_progress(self, message: str) -> None:
        if not self._closing and self._account_action != "remove":
            self._window.show_spam_status(message)
            self._queue_progress_snapshot()

    def _classification_finished(self, future: Future[str]) -> None:
        self._classifying = False
        if self._account_action == "remove":
            self._classify_again = False
            return
        if self._closing:
            return
        try:
            status = future.result()
        except Exception:
            status = "Spam classification could not finish."
        if status and self._syncing:
            self._sync_classification_failed = True
        self._window.show_spam_status(status)
        classify_again = self._classify_again
        self._classify_again = False
        if classify_again and not status:
            self._start_classification()
        self.start()

    def _refresh_finished(self, future: Future[MailboxResult]) -> None:
        self._refreshing = False
        if self._account_action:
            return
        self._syncing = False
        if self._closing:
            self._window.close()
            return
        try:
            result = future.result()
        except Exception:
            result = MailboxResult(
                "Gmail operation could not finish. Refresh and check Gmail before trying again.",
                online=False,
            )
        self._online = result.online and not self._network_unavailable()
        self._update_connection_status()
        self._prompt_after_load = self._try_saved_sign_in and result.needs_app_password
        self._try_saved_sign_in = False
        if self._sign_in_dialog is not None:
            self._sign_in_dialog.show_failure(result.message)
        self._status_after_load = result.message
        if result.refreshed and not self._sync_classification_failed:
            self._start_classification()
        self.start()

    def _show_snapshot(self, generation: int, future: Future[InboxSnapshot], progressive: bool) -> None:
        if self._closing or self._account_action or generation != self._snapshot_generation:
            return
        try:
            snapshot = future.result()
        except Exception:
            self._window.show_action_status("Could not open the local cache. Check the cache path and restart Σ Mail.")
            return
        keep_reading = False
        if progressive and self._selected_content is not None:
            message_id = self._selected_content.headers.id
            previous = self._snapshot
            was_classified = message_id in previous.classified_ids
            is_classified = message_id in snapshot.classified_ids
            keep_reading = (
                self._selected_content.completeness == "complete"
                and was_classified == is_classified
                and previous.spam_sources.get(message_id) == snapshot.spam_sources.get(message_id)
            )
        self._account = snapshot.account
        self._snapshot = snapshot
        if self._initial_snapshot:
            self._initial_snapshot = False
            if not self._syncing and any(
                mail.id not in snapshot.classified_ids
                for mail in snapshot.incoming_messages(online=False)
            ):
                self._start_classification()
        self._render_folders(keep_reading=keep_reading)
        if self._snapshot_trace is not None:
            self._snapshot_trace.mark("ui_completion")
            self._snapshot_trace = None
        self._window.new_action.setEnabled(True)
        self._window.search_button.setEnabled(True)
        self._update_connection_status()
        self._update_account_actions()
        if self._refreshing or self._mutating:
            return
        self._connect.setEnabled(True)
        self._window.refresh_action.setEnabled(
            bool(self._account) and not self._manually_disconnected
        )
        self._update_account_actions()
        status = self._status_after_load
        self._status_after_load = ""
        if status:
            self._window.show_action_status(status)
        elif not self._account:
            self._window.show_action_status("Connect to Gmail to download your Inbox.")
        self._update_folder_actions()
        if self._prompt_after_load:
            self._prompt_after_load = False
            QTimer.singleShot(0, lambda: self._prompt_for_app_password(status))

    def _render_folders(self, *, keep_reading: bool = False) -> None:
        needs_review = Folder("review", "Needs review")
        review_folders = (needs_review,) if self._folder_messages(needs_review.id) else ()
        if self._folder_id == needs_review.id and not review_folders:
            self._folder_id = self._inbox.id
        standard_folders = (
            self._inbox,
            Folder("drafts", "Drafts", role="drafts"),
            Folder("sent", "Sent", role="sent"),
            Folder("spam", "Spam"),
            *review_folders,
            *(folder for folder in self._snapshot.folders if folder.role == "trash"),
        )
        gmail_folders = tuple(
            folder for folder in self._snapshot.folders if folder.role == "mail"
        )
        counts = {}
        for folder in (*standard_folders, *gmail_folders):
            messages = self._folder_messages(folder.id)
            counts[folder.id] = (
                len(messages),
                sum(not mail.is_read for mail in messages),
            )
        with QSignalBlocker(self._window.folders):
            self._window.show_folders(
                standard_folders, counts, gmail_folders=gmail_folders
            )
            self._window.select_folder(self._folder_id)
        self._render_messages(keep_selection=True, keep_reading=keep_reading)

    def _select_folder(self, folder_id: str | None) -> None:
        if folder_id is None:
            return
        self._discard_search()
        self._folder_id = folder_id
        self._render_messages(keep_selection=False)
        folder = self._mail_folder(folder_id)
        if self._syncing and self._online and not self._account_action:
            if folder is None and folder_id in ("sent", "review"):
                role = "sent" if folder_id == "sent" else "junk"
                folder = next((
                    item for item in self._snapshot.folders
                    if item.role == role and item.provider_present
                ), None)
            if folder is not None and folder.provider_present:
                self._service.prioritize_folder(folder.id)
            return
        if (
            folder is not None
            and folder.id != self._inbox.id
            and folder.provider_present
            and self._folder_actions_available()
        ):
            self._start_refresh(Access(self._account), folder.id)

    def _folder_messages(self, folder_id: str) -> tuple[MessageSummary, ...]:
        folder = self._mail_folder(folder_id)
        if folder_id in ("inbox", "spam", "review"):
            incoming = self._snapshot.incoming_messages(online=self._online)
            classified = self._snapshot.classified_ids
            spam = self._snapshot.spam_ids
            if folder_id == "spam":
                return tuple(mail for mail in incoming if mail.id in spam)
            if folder_id == "review":
                return tuple(
                    mail for mail in incoming
                    if mail.id not in classified and not self._is_pending_inbox_message(mail)
                )
            return tuple(
                mail for mail in incoming
                if mail.id not in spam
                and (mail.id in classified or self._is_pending_inbox_message(mail))
            )
        if folder_id == "drafts":
            return self._snapshot.drafts
        if folder_id == "sent":
            return self._snapshot.sent_messages(online=self._online)
        messages = self._snapshot.folder_messages.get(folder_id, ())
        if self._online and folder is not None and folder.provider_present:
            return tuple(message for message in messages if message.provider_present)
        return messages

    def _is_pending_inbox_message(self, message: MessageSummary) -> bool:
        return (
            (self._classifying or (self._syncing and not self._sync_classification_failed))
            and message.provider_present
            and message.id not in self._snapshot.classified_ids
            and remote_folder_id(message.id) == self._inbox.id
        )

    def _render_messages(self, *, keep_selection: bool, keep_reading: bool = False) -> None:
        if self._search_view is None:
            messages = self._folder_messages(self._folder_id)
        else:
            query, result = self._search_view
            messages = result.messages
        selected = set(self._selected_ids()) if keep_selection else set()
        previous = self._messages
        self._messages = {message.id: message for message in messages}
        with QSignalBlocker(self._window.messages):
            if self._search_view is None:
                self._window.show_messages(messages, folder_selected=True)
            else:
                self._window.show_search_results(
                    messages, query, missing_bodies=result.missing_bodies
                )
        self._window.restore_message_selection(selected)
        if keep_reading and len(selected) == 1:
            (message_id,) = selected
            message = self._messages.get(message_id)
            if message is not None and message == previous.get(message_id):
                self._update_folder_actions()
                return
        self._select_message()

    def _select_message(self) -> None:
        self._body_request += 1
        request = self._body_request
        self._selected_draft = None
        self._open_draft_on_load = False
        self._selected_content = None
        items = self._window.messages.selectedItems()
        selected_id = items[0].data(0, Qt.ItemDataRole.UserRole) if len(items) == 1 else None
        if self._priority_read_id is not None and selected_id != self._priority_read_id:
            self._priority_read_id = None
            self._service.clear_message_priority()
        can_correct_spam = bool(self._selected_incoming_messages())
        self._window.mark_spam_action.setEnabled(can_correct_spam)
        self._window.mark_not_spam_action.setEnabled(can_correct_spam)
        self._update_whitelist_controls()
        self._update_folder_actions()
        if not items or self._closing:
            self._window.show_no_selection()
            return
        if len(items) > 1:
            self._window.show_no_selection()
            self._window.subject.setText(f"{len(items)} messages selected")
            self._window.show_content_status("Select one message to read it.")
            return
        message_id = items[0].data(0, Qt.ItemDataRole.UserRole)
        message = self._messages.get(message_id)
        if message is None:
            return
        self._show_received_message(message, None)
        local_sent = (
            any(mail.id == message_id for mail in self._snapshot.sent)
            if self._search_view is None
            else message_id in self._search_view[1].local_sent_ids
        )
        if message.is_draft or local_sent:
            self._window.edit_draft_action.setEnabled(False)
            future = self._service.read_draft(message_id)
            future.add_done_callback(
                lambda result: self.draft_ready.emit(request, result)
            )
            return
        future = self._service.read_body(message_id)
        future.add_done_callback(lambda result: self.body_ready.emit(request, result))

    def search(self, query: str) -> None:
        if self._closing or not self._window.search_button.isEnabled():
            return
        self._search_request += 1
        request = self._search_request
        self._search_running = True
        self._window.show_search_status("Searching…", running=True)
        advanced = self._window.search_mode.currentText() == "Advanced"
        self._service.search(query, advanced).add_done_callback(
            lambda result: self.search_ready.emit(request, (query, result))
        )

    def _search_finished(
        self, request: int, response: tuple[str, Future[SearchOutcome]]
    ) -> None:
        if self._closing or request != self._search_request or not self._search_running:
            return
        self._search_running = False
        query, future = response
        try:
            result = future.result()
        except Exception:
            result = SearchOutcome(error="The search worker could not finish.")
        if result.error:
            self._window.show_search_status(result.error)
            return
        self._search_view = (query, result)
        self._render_messages(keep_selection=False)
        status = (
            f"{len(result.messages)} matches." if result.messages else "No matches."
        )
        self._window.show_search_status(status)

    def cancel_search(self) -> None:
        if self._search_running:
            self._invalidate_search()
            self._window.show_search_status("Search cancelled.")

    def _invalidate_search(self) -> None:
        self._search_request += 1
        self._search_running = False
        self._service.cancel_search()

    def _discard_search(self) -> None:
        self._invalidate_search()
        self._search_view = None
        self._window.show_search_status("")

    def clear_search(self) -> None:
        self._discard_search()
        self._window.search_input.clear()
        with QSignalBlocker(self._window.folders):
            self._window.select_folder(self._folder_id)
        self._render_messages(keep_selection=False)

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
        self._show_received_message(message, result)
        if (
            isinstance(result, MissingContent) and result.coverage == PENDING_BODY
            and self._online and self._syncing and not self._account_action
        ):
            if message.id != self._priority_read_id:
                self._priority_read_id = message.id
                self._service.prioritize_message(message.id)
            self._window.show_content_status("Downloading message body…")

    def _show_received_message(
        self, message: MessageSummary, result: ContentResult | None
    ) -> None:
        source = self._mail_folder(remote_folder_id(message.id))
        source_notice = ""
        if source is not None and source.role == "junk":
            source_notice = (
                "Stored in Gmail Spam."
                if message.provider_present
                else "Downloaded from Gmail Spam."
            )
        elif self._is_pending_inbox_message(message):
            source_notice = "Spam check pending."
        self._window.show_message(
            message,
            result,
            spam_source=self._snapshot.spam_sources.get(message.id),
            source_notice=source_notice,
        )

    def _show_draft(
        self, request: int, future: Future[Draft | None | StorageFailure]
    ) -> None:
        if self._closing or request != self._body_request:
            return
        open_on_load = self._open_draft_on_load
        self._open_draft_on_load = False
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
            if summary.is_draft:
                self._window.edit_draft_action.setEnabled(
                    draft.id != self._deleting_draft_id
                )
                self._window.delete_draft_action.setEnabled(
                    not summary.submission_locked and self._deleting_draft_id is None
                )
            if summary.submission_locked:
                self._window.show_content_status(UNCERTAIN_MESSAGE)
            elif not summary.is_draft:
                sent_status = (
                    "Confirmed in Gmail Sent."
                    if summary.gmail_message_id
                    else "Awaiting confirmation in Gmail Sent."
                )
                self._window.show_content_status(f"Gmail accepted the submission. {sent_status}")
            if open_on_load and summary.is_draft:
                self.open_selected_draft()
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
        ids = self._selected_ids()
        if len(ids) != 1 or ids[0] == self._deleting_draft_id:
            return
        summary = self._messages[ids[0]]
        if not summary.is_draft:
            return
        if self._selected_draft is not None:
            self._open_editor(
                self._selected_draft, saved=True, blocked=summary.submission_locked
            )
        else:
            self._open_draft_on_load = True

    def delete_selected_draft(self) -> None:
        draft = self._selected_draft
        if (
            draft is None or self._deleting_draft_id is not None
            or self._closing or self._account_action
        ):
            return
        if self._messages[draft.id].submission_locked:
            return
        if draft.id in self._editors:
            self._window.show_action_status("Close the draft editor before deleting this draft.")
            return
        if not self._window.confirm_draft_deletion(draft.subject):
            return
        self._deleting_draft_id = draft.id
        self._window.edit_draft_action.setEnabled(False)
        self._window.delete_draft_action.setEnabled(False)
        self._service.delete_draft(draft).add_done_callback(self.draft_deleted.emit)

    def _draft_deletion_finished(self, future: Future[StorageFailure | None]) -> None:
        draft_id = self._deleting_draft_id
        self._deleting_draft_id = None
        if self._closing or self._account_action:
            return
        try:
            failure = future.result()
        except Exception:
            failure = StorageFailure("Could not delete the draft from local storage.")
        if failure is None:
            if self._selected_draft is not None and self._selected_draft.id == draft_id:
                self._selected_draft = None
            self._window.show_action_status("Draft deleted from this device.")
        else:
            self._window.show_action_status(f"Draft not deleted. {failure.reason}")
        self.start()

    def _open_editor(self, draft: Draft, *, saved: bool, blocked: bool = False) -> None:
        editor = self._editors.get(draft.id)
        if editor is not None:
            editor.window.raise_()
            editor.window.activateWindow()
            return
        window = ComposerWindow(self._window, demo=False)
        editor = LocalDraftController(
            self._service, window, draft, saved=saved, blocked=blocked, online=self._online,
            on_sent_reconciled=self.sent_reconciled.emit,
        )
        self._templates.attach_composer(window)
        self._editors[draft.id] = editor
        editor.saved.connect(self.start)
        editor.submitted.connect(self._window.show_action_status)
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
        if self._account_action:
            event.ignore()
            return
        self._waiting_for_editor = None
        for draft_id, editor in tuple(self._editors.items()):
            if not editor.window.close():
                if editor.close_pending:
                    self._waiting_for_editor = draft_id
                event.ignore()
                return
        self._closing = True
        self._invalidate_search()
        if self._refreshing or self._mutating:
            self._service.cancel()
            self._window.show_action_status("Closing after the current IMAP operation…")
            event.ignore()
        else:
            event.accept()
