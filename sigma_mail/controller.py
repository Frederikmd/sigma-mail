"""Mailbox selection, search and composer orchestration."""

from typing import Literal

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtCore import QSignalBlocker

from .composer import ComposerWindow
from .composer_controller import ComposerController, prepare_draft
from .models import (
    ActionFailure,
    AvailableContent,
    Draft,
    MailRepository,
    MessageSummary,
)
from .widgets import MailboxWindow


class MailboxController:
    def __init__(
        self, repository: MailRepository, window: MailboxWindow, sender: str = ""
    ) -> None:
        self._repository = repository
        self._window = window
        self._messages: dict[str, MessageSummary] = {}
        self._sender = sender
        self._search_query: str | None = None
        self._folder_before_search: str | None = None
        self.simulated_offline = False
        self.composers: dict[str, ComposerController] = {}
        self.selected_folder_id: str | None = None
        self.selected_message_id: str | None = None
        window.folder_selected.connect(self.select_folder)
        window.message_selected.connect(self.select_message)
        window.new_requested.connect(self.new_message)
        window.reply_requested.connect(lambda: self.compose_from_selected("reply"))
        window.forward_requested.connect(lambda: self.compose_from_selected("forward"))
        window.edit_draft_requested.connect(self.edit_selected_draft)
        window.search_requested.connect(self.search)
        window.clear_search_requested.connect(self.clear_search)
        window.simulation_changed.connect(self.set_simulated_offline)
        window.close_requested.connect(self.close_mailbox)
        window.move_requested.connect(self.move_selected)
        window.delete_requested.connect(self.delete_selected)
        window.new_folder_requested.connect(self.new_folder)
        window.toggle_read_requested.connect(self.toggle_read)

    def start(self) -> None:
        folders = self._repository.list_folders()
        self._refresh_folders()
        if folders:
            self._window.select_folder(folders[0].id)
        else:
            self.select_folder(None)

    def _refresh_folders(self) -> None:
        folders = self._repository.list_folders()
        counts = {}
        for folder in folders:
            messages = self._repository.list_messages(folder.id)
            counts[folder.id] = (
                len(messages),
                sum(not mail.is_read for mail in messages),
            )
        with QSignalBlocker(self._window.folders):
            self._window.show_folders(folders, counts)
            if self.selected_folder_id is not None:
                self._window.select_folder(self.selected_folder_id)

    def select_folder(self, folder_id: str | None) -> None:
        self._search_query = None
        self._window.search_input.clear()
        self.selected_folder_id = folder_id
        self.selected_message_id = None
        self._messages = {}
        self._window.show_no_selection()
        messages = ()
        if folder_id is not None:
            messages = self._repository.list_messages(folder_id)
        self._messages = {message.id: message for message in messages}
        self._window.show_messages(messages, folder_id is not None)
        self._update_actions()

    def select_message(self, message_id: str | None) -> None:
        if message_id is None or message_id not in self._messages:
            self.selected_message_id = None
            self._window.show_no_selection()
            self._update_actions()
            return

        summary = self._messages[message_id]
        self.selected_message_id = summary.id
        # Only the in-memory implementation runs synchronously in this stage.
        # Future storage reads must be queued to its owning worker here.
        result = self._repository.read_body(summary.id)
        self._window.show_message(summary, result)
        self._update_actions()

    def search(self, query: str) -> None:
        if not query:
            self.clear_search()
            return
        if self._search_query is None:
            self._folder_before_search = self.selected_folder_id
        self._search_query = query
        self.selected_folder_id = None
        self._window.search_input.setText(query)
        self._refresh_messages()

    def clear_search(self) -> None:
        if self._search_query is None:
            self._window.search_input.clear()
            return
        self._search_query = None
        folder_id = self._folder_before_search
        self._window.search_input.clear()
        if folder_id is None:
            self.select_folder(None)
        else:
            self._window.select_folder(folder_id)

    def _refresh_messages(self, saved_id: str | None = None) -> None:
        selected_id = self.selected_message_id
        self.selected_message_id = None
        self._window.show_no_selection()
        if self._search_query is not None:
            messages = self._repository.search_downloaded(self._search_query)
        elif self.selected_folder_id is not None:
            messages = self._repository.list_messages(self.selected_folder_id)
        else:
            messages = ()
        self._messages = {message.id: message for message in messages}
        if self._search_query is not None:
            self._window.show_search_results(messages, self._search_query)
        else:
            self._window.show_messages(messages, self.selected_folder_id is not None)
        if selected_id in self._messages:
            self._window.select_message(selected_id)
        elif saved_id in self._messages:
            self._window.select_message(saved_id)
        self._update_actions()

    def _repository_changed(self, message_id: str | None = None) -> None:
        self._refresh_folders()
        self._refresh_messages(message_id)

    def _submitted(self, message_id: str) -> None:
        self._repository_changed(message_id)
        self._window.show_action_status("Simulated submission - nothing was sent.")

    def new_message(self) -> None:
        self._open_composer(prepare_draft(self._sender))

    def compose_from_selected(self, mode: Literal["reply", "forward"]) -> None:
        message_id = self.selected_message_id
        if message_id is None:
            return
        source = self._repository.read_body(message_id)
        if (
            not isinstance(source, AvailableContent)
            or source.completeness != "complete"
            or source.headers.is_draft
        ):
            return
        self._open_composer(prepare_draft(self._sender, mode, source))

    def edit_selected_draft(self) -> None:
        if self.selected_message_id is None:
            return
        draft = self._repository.read_draft(self.selected_message_id)
        if draft is not None:
            self._open_composer(draft, saved=True)

    def _open_composer(self, draft: Draft, saved: bool = False) -> None:
        existing = self.composers.get(draft.id)
        if existing is not None:
            existing.window.show()
            existing.window.raise_()
            existing.window.activateWindow()
            return
        window = ComposerWindow(self._window)
        controller = ComposerController(
            self._repository,
            window,
            draft,
            self._repository_changed,
            saved,
            on_submitted=self._submitted,
        )
        self.composers[draft.id] = controller
        window.closed.connect(lambda: self.composers.pop(draft.id, None))
        controller.set_simulated_offline(self.simulated_offline)
        window.show()
        window.to_field.setFocus()

    def set_simulated_offline(self, offline: bool) -> None:
        self.simulated_offline = offline
        self._window.show_simulation(offline)
        for composer in self.composers.values():
            composer.set_simulated_offline(offline)
        self._update_actions()

    def _ordinary_selected(self) -> MessageSummary | None:
        if self.selected_message_id is None:
            return None
        message = self._messages.get(self.selected_message_id)
        if message is None or message.is_draft:
            return None
        return message

    def _in_trash(self, message_id: str) -> bool:
        for folder in self._repository.list_folders():
            if folder.role == "trash":
                return any(
                    message.id == message_id
                    for message in self._repository.list_messages(folder.id)
                )
        return False

    def _update_actions(self) -> None:
        message = self._ordinary_selected()
        self._window.set_mailbox_actions(
            not self.simulated_offline,
            message is not None,
            message is not None and not self._in_trash(message.id),
            message.is_read if message is not None else False,
        )

    def move_selected(self) -> None:
        message = self._ordinary_selected()
        if self.simulated_offline or message is None:
            return
        destinations = tuple(
            folder
            for folder in self._repository.list_folders()
            if folder.role != "drafts"
        )
        destination_id = self._window.choose_move_destination(
            destinations, self.selected_folder_id
        )
        if destination_id is None:
            return
        result = self._repository.move_message(
            message.id, destination_id, self.selected_folder_id
        )
        if isinstance(result, ActionFailure):
            self._window.show_action_status(result.reason)
            return
        if destination_id != self.selected_folder_id:
            self.selected_message_id = None
        self._repository_changed()
        self._window.show_action_status("Message moved (simulated).")

    def delete_selected(self) -> None:
        message = self._ordinary_selected()
        if self.simulated_offline or message is None or self._in_trash(message.id):
            return
        result = self._repository.trash_message(message.id)
        if isinstance(result, ActionFailure):
            self._window.show_action_status(result.reason)
            return
        self.selected_message_id = None
        self._repository_changed()
        self._window.show_action_status("Message moved to Trash (simulated).")

    def new_folder(self) -> None:
        if self.simulated_offline:
            return
        name = self._window.prompt_folder_name()
        if name is None:
            return
        result = self._repository.create_folder(name)
        if isinstance(result, ActionFailure):
            self._window.show_action_status(result.reason)
            return
        self._refresh_folders()
        self._window.show_action_status(f"Folder created (simulated): {result.name}")

    def toggle_read(self) -> None:
        message = self._ordinary_selected()
        if self.simulated_offline or message is None:
            return
        result = self._repository.set_read(message.id, not message.is_read)
        if isinstance(result, ActionFailure):
            self._window.show_action_status(result.reason)
            return
        self._repository_changed()
        self._window.show_action_status("Read status changed (simulated).")

    def close_mailbox(self, event: QCloseEvent) -> None:
        for composer in list(self.composers.values()):
            if not composer.window.close():
                event.ignore()
                return
        event.accept()
