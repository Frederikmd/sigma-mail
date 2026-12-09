"""Save immutable composer snapshots through the SQLite worker."""

from collections.abc import Callable
from concurrent.futures import Future

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QMessageBox

from .action_trace import ActionTrace, begin_action
from .composer import ComposerWindow
from .gmail_smtp import UNCERTAIN_MESSAGE
from .inbox_service import InboxService
from .models import Draft, DraftSaved, FieldError, SendResult, StorageFailure
from .validation import validate_submission


class LocalDraftController(QObject):
    saved = pyqtSignal()
    submitted = pyqtSignal(str)
    close_aborted = pyqtSignal()
    _write_finished = pyqtSignal(object, object)
    _send_finished = pyqtSignal(object)

    def __init__(
        self,
        service: InboxService,
        window: ComposerWindow,
        draft: Draft,
        *,
        saved: bool,
        blocked: bool = False,
        online: bool = True,
        on_sent_reconciled: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(window)
        self._service = service
        self._on_sent_reconciled = on_sent_reconciled
        self._send_trace: ActionTrace | None = None
        self.window = window
        self._saved = saved
        self._baseline = draft
        self._saving = False
        self._sending = False
        self._blocked = blocked
        self._online = online
        self._discard_on_close = False
        self.close_pending = False

        window.load_draft(draft)
        window.content_changed.connect(self._show_status)
        window.save_requested.connect(self.save)
        window.send_requested.connect(self.send)
        window.close_requested.connect(self.request_close)
        self._write_finished.connect(
            self._finish_save, Qt.ConnectionType.QueuedConnection
        )
        self._send_finished.connect(
            self._finish_send, Qt.ConnectionType.QueuedConnection
        )
        self._update_controls()
        self._show_status()
        if blocked:
            window.save_status.setText(UNCERTAIN_MESSAGE)

    def _modified(self) -> bool:
        return self.window.current_draft(self._baseline) != self._baseline

    def _show_status(self) -> None:
        if self._sending or self._blocked:
            return
        self.window.clear_field_errors()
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
        if self._saving or self._sending or self._blocked:
            return
        draft = self.window.current_draft(self._baseline)
        self._saving = True
        self._update_controls()
        self._show_status()
        future = self._service.save_draft(draft)
        future.add_done_callback(
            lambda result: self._write_finished.emit(draft, result)
        )

    def _finish_save(
        self, draft: Draft, future: Future[DraftSaved | StorageFailure]
    ) -> None:
        self._saving = False
        self._update_controls()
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

    def _update_controls(self) -> None:
        enabled = not (self._saving or self._sending or self._blocked)
        self.window.save_button.setEnabled(enabled)
        self.window.set_send_available(
            enabled and self._online,
            "Submit this message through Gmail SMTP."
            if self._online
            else "Connect to Gmail before sending.",
        )
        self.window.set_fields_read_only(self._sending or self._blocked)

    def send(self) -> None:
        trace = begin_action("send")
        if self._saving or self._sending or self._blocked or not self._online:
            return
        draft = self.window.current_draft(self._baseline)
        self.window.clear_field_errors()
        validation = validate_submission(draft)
        if isinstance(validation, FieldError):
            self.window.show_field_error(validation)
            self.window.save_status.setText(
                "Message not submitted. Correct the highlighted field."
            )
            if trace is not None:
                trace.mark("ui_completion", "outcome=invalid_recipient")
            return
        self._sending = True
        self._update_controls()
        self.window.save_status.setText("Submitting through Gmail…")
        previous = self._baseline if self._saved else None
        self._send_trace = trace
        self._service.send_draft(
            draft, previous, trace=trace, on_sent_reconciled=self._on_sent_reconciled,
        ).add_done_callback(
            self._send_finished.emit
        )

    def _finish_send(self, future: Future[SendResult | FieldError]) -> None:
        trace = self._send_trace
        self._send_trace = None
        if trace is not None:
            trace.mark("ui_result")
        self._sending = False
        self.close_pending = False
        try:
            result = future.result()
        except Exception:
            result = SendResult(error=UNCERTAIN_MESSAGE, blocked=True)
        if isinstance(result, FieldError):
            self._update_controls()
            self.window.show_field_error(result)
            self.window.save_status.setText(
                "Message not submitted. Correct the highlighted field."
            )
            self.close_aborted.emit()
            if trace is not None:
                trace.mark("ui_completion", "outcome=invalid_recipient")
            return
        if result.saved_draft is not None:
            self._baseline = result.saved_draft
            self._saved = True
            self.window.setWindowModified(False)
        self._blocked = result.blocked
        self._update_controls()
        if result.submission is None:
            status = f"Message not submitted. {result.error}"
        else:
            status = " ".join(
                filter(
                    None, (result.submission.message, result.error, result.sent_status)
                )
            )
        self.window.save_status.setText(status)
        self.saved.emit()
        if (
            result.submission
            and result.submission.state == "accepted"
            and not result.error
        ):
            self.submitted.emit(status)
            self.window.close()
        else:
            self.close_aborted.emit()
        if trace is not None:
            outcome = result.submission.state if result.submission else "failed"
            trace.mark("ui_completion", f"outcome={outcome}")

    def set_online(self, online: bool) -> None:
        self._online = online
        self._update_controls()

    def discard_for_account_removal(self) -> None:
        self._discard_on_close = True
        self.window.close()

    def request_close(self, event: QCloseEvent) -> None:
        if self._discard_on_close:
            event.accept()
            return
        if self._saving or self._sending:
            self.close_pending = True
            event.ignore()
            return
        if self._modified():
            choice = self.window.ask_close_choice()
            if choice == QMessageBox.StandardButton.Save and not self._blocked:
                self.close_pending = True
                self.save()
                event.ignore()
                return
            if choice != QMessageBox.StandardButton.Discard:
                event.ignore()
                return
        event.accept()
