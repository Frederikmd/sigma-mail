"""Separate composer presentation; fields are snapshots, never storage access."""

from dataclasses import replace

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QCloseEvent
from PyQt6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .models import Draft, FieldError, MailTemplate


class ComposerWindow(QWidget):
    save_requested = pyqtSignal()
    send_requested = pyqtSignal()
    template_requested = pyqtSignal(str)
    save_template_requested = pyqtSignal()
    manage_templates_requested = pyqtSignal()
    recipients_changed = pyqtSignal()
    content_changed = pyqtSignal()
    close_requested = pyqtSignal(object)
    closed = pyqtSignal()

    def __init__(self, parent: QWidget, *, demo: bool = True) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self._demo = demo
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        title = "Write email - Temporary demo draft[*]" if demo else "Local draft[*]"
        self.setWindowTitle(title)
        self.resize(760, 710)
        self.setMinimumSize(620, 590)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(9)
        self.notice = QLabel(
            "Demo - fictional data; no account connected.\n"
            "Temporary draft: saved only until this application closes."
            if demo
            else "This draft is stored on this device and can be edited offline."
        )
        self.notice.setProperty("muted", True)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)

        self.mode_status = QLabel()
        self.mode_status.setWordWrap(True)
        layout.addWidget(self.mode_status)
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(7)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.to_field = QLineEdit()
        self.cc_field = QLineEdit()
        self.bcc_field = QLineEdit()
        self.subject_field = QLineEdit()
        self.field_errors: dict[str, QLabel] = {}
        for key, title, field in (
            ("to", "&To:", self.to_field),
            ("cc", "&CC:", self.cc_field),
            ("bcc", "&BCC:", self.bcc_field),
            ("subject", "&Subject:", self.subject_field),
        ):
            field.setAccessibleName(title.replace("&", "").rstrip(":"))
            field.textChanged.connect(lambda: self.content_changed.emit())
            if key != "subject":
                field.textChanged.connect(lambda: self.recipients_changed.emit())
            panel = QWidget()
            row = QVBoxLayout(panel)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            error = QLabel()
            error.setTextFormat(Qt.TextFormat.PlainText)
            error.setWordWrap(True)
            error.setProperty("validationError", True)
            error.setAccessibleName(f"{key.upper()} validation error")
            error.hide()
            self.field_errors[key] = error
            row.addWidget(field)
            row.addWidget(error)
            label = QLabel(title)
            label.setBuddy(field)
            form.addRow(label, panel)
        self.to_field.setPlaceholderText("Recipients, separated by commas")
        layout.addLayout(form)
        body_label = QLabel("&Body:")
        self.body_field = QPlainTextEdit()
        self.body_field.setAccessibleName("Draft body")
        self.body_field.document().setDocumentMargin(10)
        self.body_field.setTabChangesFocus(True)
        self.body_field.textChanged.connect(self.content_changed.emit)
        body_label.setBuddy(self.body_field)
        layout.addWidget(body_label)
        layout.addWidget(self.body_field, 1)

        template_panel = QWidget()
        template_row = QHBoxLayout(template_panel)
        template_row.setContentsMargins(0, 0, 0, 0)
        template_label = QLabel("&Template:")
        self.templates = QComboBox()
        self.templates.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.templates.setMinimumContentsLength(8)
        self.templates.setAccessibleName("Template")
        template_label.setBuddy(self.templates)
        self.apply_button = QPushButton("Apply template" if demo else "Use template")
        self.apply_button.clicked.connect(self._request_template)
        template_row.addWidget(template_label)
        template_row.addWidget(self.templates, 1)
        template_row.addWidget(self.apply_button)
        self.save_template_button = QPushButton("Save as template")
        self.save_template_button.clicked.connect(self.save_template_requested.emit)
        template_row.addWidget(self.save_template_button)
        self.manage_templates_button = QPushButton("Manage templates")
        self.manage_templates_button.clicked.connect(
            self.manage_templates_requested.emit
        )
        template_row.addWidget(self.manage_templates_button)
        layout.addWidget(template_panel)

        self.suggestion_panel = QWidget()
        suggestion_row = QHBoxLayout(self.suggestion_panel)
        suggestion_row.setContentsMargins(0, 0, 0, 0)
        suggestion_label = QLabel("S&uggested template:")
        self.suggestions = QComboBox()
        self.suggestions.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.suggestions.setMinimumContentsLength(8)
        self.suggestions.setAccessibleName("Suggested template")
        suggestion_label.setBuddy(self.suggestions)
        self.use_suggestion_button = QPushButton("Use suggestion")
        self.use_suggestion_button.clicked.connect(self._request_suggestion)
        suggestion_row.addWidget(suggestion_label)
        suggestion_row.addWidget(self.suggestions, 1)
        suggestion_row.addWidget(self.use_suggestion_button)
        layout.addWidget(self.suggestion_panel)
        self.suggestion_panel.hide()

        self.save_status = QLabel()
        self.save_status.setWordWrap(True)
        self.save_status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.save_status)
        buttons = QHBoxLayout()
        self.send_button = QPushButton("Send (simulated)" if demo else "Send")
        self.send_button.setProperty("primary", True)
        self.send_button.clicked.connect(lambda: self.send_requested.emit())
        self.save_button = QPushButton("Save draft")
        self.save_button.clicked.connect(lambda: self.save_requested.emit())
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        buttons.addWidget(self.send_button)
        buttons.addStretch()
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        if not demo:
            self.mode_status.hide()
            self.apply_button.setEnabled(False)
        else:
            self.save_template_button.hide()
            self.manage_templates_button.hide()
        save_action = QAction(self)
        save_action.setShortcut("Ctrl+S")
        save_action.triggered.connect(lambda: self.save_requested.emit())
        self.addAction(save_action)
        close_action = QAction(self)
        close_action.setShortcut("Esc")
        close_action.triggered.connect(self.close)
        self.addAction(close_action)

    def load_draft(self, draft: Draft) -> None:
        self.to_field.setText(draft.to)
        self.cc_field.setText(draft.cc)
        self.bcc_field.setText(draft.bcc)
        self.set_content(draft.subject, draft.body)

    def current_draft(self, original: Draft) -> Draft:
        return replace(
            original,
            to=self.to_field.text(),
            cc=self.cc_field.text(),
            bcc=self.bcc_field.text(),
            subject=self.subject_field.text(),
            body=self.body_field.toPlainText(),
        )

    def set_content(self, subject: str, body: str) -> None:
        self.subject_field.setText(subject)
        self.body_field.setPlainText(body)

    def show_templates(self, templates: tuple[MailTemplate, ...]) -> None:
        self._set_template_choices(self.templates, templates)
        self.apply_button.setEnabled(
            bool(templates) and not self.subject_field.isReadOnly()
        )

    def show_suggestions(self, templates: tuple[MailTemplate, ...]) -> None:
        self._set_template_choices(self.suggestions, templates)
        self.suggestion_panel.setVisible(bool(templates))

    @staticmethod
    def _set_template_choices(
        choice: QComboBox, templates: tuple[MailTemplate, ...]
    ) -> None:
        selected = choice.currentData()
        choice.clear()
        for template in templates:
            choice.addItem(template.name, template.id)
        index = choice.findData(selected)
        if index >= 0:
            choice.setCurrentIndex(index)

    def show_simulation(self, offline: bool) -> None:
        mode = "Simulated offline" if offline else "Simulated online"
        self.mode_status.setText(
            f"{mode} - nothing is actually sent. "
            + (
                "Sending requires a connection; no automatic queue."
                if offline
                else "Send creates a temporary simulated Sent copy only."
            )
        )

    def set_send_available(self, available: bool, reason: str) -> None:
        self.send_button.setEnabled(available)
        self.send_button.setToolTip(reason)

    def set_fields_read_only(self, read_only: bool) -> None:
        for field in (self.to_field, self.cc_field, self.bcc_field, self.subject_field):
            field.setReadOnly(read_only)
        self.body_field.setReadOnly(read_only)
        if not self._demo:
            self.templates.setEnabled(not read_only)
            self.apply_button.setEnabled(not read_only and self.templates.count() > 0)
            self.save_template_button.setEnabled(not read_only)
            self.suggestion_panel.setEnabled(not read_only)

    def clear_field_errors(self) -> None:
        for error in self.field_errors.values():
            error.clear()
            error.hide()

    def show_field_error(self, error: FieldError) -> None:
        self.clear_field_errors()
        label = self.field_errors[error.field]
        label.setText(error.message)
        label.show()
        getattr(self, f"{error.field}_field").setFocus()

    def show_submitted(self) -> None:
        self.setWindowTitle("Simulated submission - nothing was sent.")
        self.notice.setText(
            "Demo - fictional data; no account connected.\n"
            "Temporary simulated Sent copy: resets when this application closes."
        )
        self.set_fields_read_only(True)
        self.save_button.setEnabled(False)
        self.templates.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.save_status.setText("Simulated submission - nothing was sent.")

    def confirm_template_replace(self) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Replace subject and body?")
        dialog.setText("Replace the current subject and body with this template?")
        dialog.setInformativeText("To, CC and BCC will be kept.")
        replace_button = dialog.addButton("Replace", QMessageBox.ButtonRole.AcceptRole)
        cancel_button = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel_button)
        dialog.setEscapeButton(cancel_button)
        dialog.exec()
        return dialog.clickedButton() is replace_button

    def ask_close_choice(self) -> QMessageBox.StandardButton:
        if self._demo:
            title = "Save temporary draft?"
            message = (
                "Save changes for this application session before closing?\n"
                "Saved drafts also disappear when the application closes."
            )
        else:
            title = "Save local draft?"
            message = "Save your changes to this device before closing?"
        return QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )

    def _request_template(self) -> None:
        template_id = self.templates.currentData()
        if template_id is not None:
            self.template_requested.emit(template_id)

    def _request_suggestion(self) -> None:
        template_id = self.suggestions.currentData()
        if template_id is not None:
            self.template_requested.emit(template_id)

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        self.close_requested.emit(event)
        if event.isAccepted():
            self.closed.emit()
