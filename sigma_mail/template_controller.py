"""Share the committed template list between the mailbox and its composers."""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from uuid import uuid4

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QDialog, QWidget

from .composer import ComposerWindow
from .inbox_service import InboxService
from .models import MailTemplate, StorageFailure
from .template_dialogs import TemplateEditorDialog, TemplateManagerDialog
from .validation import recipient_keys


class TemplateController(QObject):
    changed = pyqtSignal(object)
    _completed = pyqtSignal(object, object)

    def __init__(self, service: InboxService, parent: QWidget) -> None:
        super().__init__(parent)
        self._service = service
        self._templates: tuple[MailTemplate, ...] = ()
        self._load_error = ""
        self._completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self._watch(self._service.list_templates(), self._loaded)

    def _watch(self, future: Future, callback: Callable) -> None:
        future.add_done_callback(lambda result: self._completed.emit(result, callback))

    def _deliver(self, future: Future, callback: Callable) -> None:
        try:
            result = future.result()
        except Exception:
            result = StorageFailure("The local template operation could not finish.")
        callback(result)

    def _loaded(self, result: tuple[MailTemplate, ...] | StorageFailure) -> None:
        if isinstance(result, StorageFailure):
            self._load_error = result.reason
        else:
            self._templates = result
            self._load_error = ""
        self.changed.emit(self._templates)

    def reset(self) -> None:
        self._loaded(())

    def _find(self, template_id: str | None) -> MailTemplate | None:
        return next((item for item in self._templates if item.id == template_id), None)

    def attach_composer(self, window: ComposerWindow) -> None:
        def update(templates: tuple[MailTemplate, ...]) -> None:
            window.show_templates(templates)
            self._suggest(window)

        self.changed.connect(update)
        window.closed.connect(lambda: self.changed.disconnect(update))
        window.recipients_changed.connect(lambda: self._suggest(window))
        window.template_requested.connect(
            lambda template_id: self._apply(window, template_id)
        )
        window.manage_templates_requested.connect(lambda: self.manage(window))
        window.save_template_requested.connect(lambda: self._save_from_composer(window))
        update(self._templates)

    def _suggest(self, window: ComposerWindow) -> None:
        recipients = set()
        for field in (window.to_field, window.cc_field, window.bcc_field):
            try:
                recipients.update(recipient_keys(field.text()))
            except ValueError:
                continue
        window.show_suggestions(
            tuple(
                item
                for item in self._templates
                if recipients.intersection(item.recipients)
            )
        )

    def _apply(self, window: ComposerWindow, template_id: str) -> None:
        template = self._find(template_id)
        if template is None or window.subject_field.isReadOnly():
            return
        if window.subject_field.text() or window.body_field.toPlainText():
            if not window.confirm_template_replace():
                return
        window.set_content(template.subject, template.body)

    def _save_from_composer(self, window: ComposerWindow) -> None:
        if window.subject_field.isReadOnly():
            return
        template = MailTemplate(
            uuid4().hex,
            "",
            window.subject_field.text(),
            window.body_field.toPlainText(),
        )
        if self._edit(window, template, create=True):
            window.save_status.setText("Template saved on this device.")

    def manage(self, parent: QWidget) -> None:
        dialog = TemplateManagerDialog(parent)

        def update(templates: tuple[MailTemplate, ...]) -> None:
            dialog.show_templates(templates)
            if self._load_error:
                dialog.status.setText(self._load_error)

        dialog.new_button.clicked.connect(
            lambda: self._edit(
                dialog, MailTemplate(uuid4().hex, "", "", ""), create=True
            )
        )
        dialog.edit_button.clicked.connect(lambda: self._edit_selected(dialog))
        dialog.delete_button.clicked.connect(lambda: self._delete_selected(dialog))
        update(self._templates)
        self.changed.connect(update)
        try:
            dialog.exec()
        finally:
            self.changed.disconnect(update)
            dialog.deleteLater()

    def _edit_selected(self, dialog: TemplateManagerDialog) -> None:
        template = self._find(dialog.selected_id())
        if template is not None:
            self._edit(dialog, template, create=False)

    def _edit(self, parent: QWidget, template: MailTemplate, *, create: bool) -> bool:
        dialog = TemplateEditorDialog(parent, template, create=create)

        def finished(result: MailTemplate | StorageFailure) -> None:
            dialog.set_busy(False)
            if isinstance(result, StorageFailure):
                dialog.status.setText(result.reason)
                return
            items = tuple(item for item in self._templates if item.id != result.id)
            self._templates = tuple(
                sorted((*items, result), key=lambda item: item.name.casefold())
            )
            self.changed.emit(self._templates)
            dialog.accept()

        def save() -> None:
            snapshot = replace(
                template,
                name=dialog.name_field.text(),
                subject=dialog.subject_field.text(),
                body=dialog.body_field.toPlainText(),
            )
            addresses = dialog.address_field.text()
            dialog.set_busy(True)
            dialog.status.setText("Saving template…")
            self._watch(
                self._service.save_template(snapshot, addresses, create=create),
                finished,
            )

        dialog.save_button.clicked.connect(save)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        return accepted

    def _delete_selected(self, dialog: TemplateManagerDialog) -> None:
        template_id = dialog.selected_id()
        if template_id is None or not dialog.confirm_delete():
            return

        def finished(result: StorageFailure | None) -> None:
            dialog.set_busy(False)
            if isinstance(result, StorageFailure):
                dialog.status.setText(result.reason)
                return
            self._templates = tuple(
                item for item in self._templates if item.id != template_id
            )
            self.changed.emit(self._templates)
            dialog.status.setText("Template deleted.")

        dialog.set_busy(True)
        dialog.status.setText("Deleting template…")
        self._watch(self._service.delete_template(template_id), finished)
