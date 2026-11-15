"""Save immutable composer snapshots through the SQLite worker."""

from concurrent.futures import Future

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QMessageBox

from .composer import ComposerWindow
from .inbox_service import InboxService
from .models import Draft, DraftSaved, StorageFailure


class LocalDraftController(QObject):
    saved = pyqtSignal()
    close_aborted = pyqtSignal()
    _write_finished = pyqtSignal(object, object)

    def __init__(
        self,
        service: InboxService,
        window: ComposerWindow,
        draft: Draft,
        *,
        saved: bool,
    ) -> None:
        super().__init__(window)
        self._service = service
        self.window = window
        self._saved = saved
        self._baseline = draft
        self._saving = False
        self.close_pending = False

        window.load_draft(draft)
        window.content_changed.connect(self._show_status)
        window.save_requested.connect(self.save)
        window.close_requested.connect(self.request_close)
        self._write_finished.connect(
            self._finish_save, Qt.ConnectionType.QueuedConnection
        )
        self._show_status()

    def _modified(self) -> bool:
        return self.window.current_draft(self._baseline) != self._baseline

    def _show_status(self) -> None:
        modified = self._modified()
        self.window.setWindowModified(modified)
        if self._saving:
            status = "Saving draft…"
        elif modified:
            status = "Unsaved changes."
        elif self._saved:
            status = "Draft saved on this device."
        else:
            status = "New local draft."
        self.window.save_status.setText(status)

    def save(self) -> None:
        if self._saving:
            return
        draft = self.window.current_draft(self._baseline)
        self._saving = True
        self.window.save_button.setEnabled(False)
        self._show_status()
        future = self._service.save_draft(draft)
        future.add_done_callback(
            lambda result: self._write_finished.emit(draft, result)
        )

    def _finish_save(
        self, draft: Draft, future: Future[DraftSaved | StorageFailure]
    ) -> None:
        self._saving = False
        self.window.save_button.setEnabled(True)
        try:
            result = future.result()
        except Exception:
            result = StorageFailure("Could not write the draft to local storage.")
        request_close = self.close_pending
        self.close_pending = False
        if isinstance(result, StorageFailure):
            self.window.save_status.setText(f"Draft not saved. {result.reason}")
            self.close_aborted.emit()
            return

        self._baseline = draft
        self._saved = True
        self._show_status()
        self.saved.emit()
        if request_close:
            if self._modified():
                self.close_aborted.emit()
            else:
                self.window.close()

    def request_close(self, event: QCloseEvent) -> None:
        if self._saving:
            self.close_pending = True
            event.ignore()
            return
        if self._modified():
            choice = self.window.ask_close_choice()
            if choice == QMessageBox.StandardButton.Save:
                self.close_pending = True
                self.save()
                event.ignore()
                return
            if choice != QMessageBox.StandardButton.Discard:
                event.ignore()
                return
        event.accept()
