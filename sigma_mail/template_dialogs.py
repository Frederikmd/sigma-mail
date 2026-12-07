"""Template management dialogs. Storage is handled by the controller."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .models import MailTemplate


class TemplateManagerDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Manage templates")
        self.resize(470, 330)
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(9)
        self.templates = QListWidget()
        self.templates.setAccessibleName("Saved templates")
        self.templates.currentItemChanged.connect(self._update_actions)
        layout.addWidget(self.templates)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        actions = QHBoxLayout()
        self.new_button = QPushButton("New template")
        self.edit_button = QPushButton("Edit")
        self.delete_button = QPushButton("Delete")
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.reject)
        self.templates.itemActivated.connect(lambda: self.edit_button.click())
        actions.addWidget(self.new_button)
        actions.addWidget(self.edit_button)
        actions.addWidget(self.delete_button)
        actions.addStretch()
        actions.addWidget(self.close_button)
        layout.addLayout(actions)
        self._update_actions()

    def selected_id(self) -> str | None:
        item = self.templates.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def show_templates(self, templates: tuple[MailTemplate, ...]) -> None:
        selected = self.selected_id()
        self.templates.clear()
        for template in templates:
            item = QListWidgetItem(template.name)
            item.setToolTip(template.name)
            item.setData(Qt.ItemDataRole.UserRole, template.id)
            self.templates.addItem(item)
            if template.id == selected:
                self.templates.setCurrentItem(item)
        if self.templates.currentRow() < 0 and templates:
            self.templates.setCurrentRow(0)

    def confirm_delete(self) -> bool:
        return (
            QMessageBox.question(
                self,
                "Delete template?",
                "Delete the selected template and its recipient associations?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        )

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.templates.setEnabled(not busy)
        self.new_button.setEnabled(not busy)
        self.close_button.setEnabled(not busy)
        self._update_actions()

    def _update_actions(self) -> None:
        enabled = not self._busy and self.selected_id() is not None
        self.edit_button.setEnabled(enabled)
        self.delete_button.setEnabled(enabled)

    def reject(self) -> None:
        if not self._busy:
            super().reject()


class TemplateEditorDialog(QDialog):
    def __init__(
        self, parent: QWidget, template: MailTemplate, *, create: bool
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("New template" if create else "Edit template")
        self.resize(575, 400)
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(9)
        self.form = QWidget()
        fields = QFormLayout(self.form)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setHorizontalSpacing(12)
        fields.setVerticalSpacing(7)
        fields.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.name_field = QLineEdit(template.name)
        self.subject_field = QLineEdit(template.subject)
        self.body_field = QPlainTextEdit(template.body)
        self.body_field.setTabChangesFocus(True)
        self.body_field.document().setDocumentMargin(10)
        self.address_field = QLineEdit(", ".join(template.recipients))
        self.address_field.setPlaceholderText("Optional, comma-separated addresses")
        fields.addRow("&Name", self.name_field)
        fields.addRow("&Subject", self.subject_field)
        fields.addRow("&Body", self.body_field)
        fields.addRow("&Recipient addresses", self.address_field)
        layout.addWidget(self.form, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.rejected.connect(self.reject)
        self.save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        layout.addWidget(self.buttons)
        self.name_field.setFocus()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.form.setEnabled(not busy)
        self.buttons.setEnabled(not busy)

    def reject(self) -> None:
        if not self._busy:
            super().reject()
