"""Collect Gmail credentials and display sign-in feedback."""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QWidget,
)

from .gmail_imap import Access
from .validation import parse_recipients


class GmailSignInDialog(QDialog):
    sign_in_requested = pyqtSignal(object)

    def __init__(self, account: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Connect to Gmail")
        form = QFormLayout(self)
        form.setContentsMargins(16, 16, 16, 16)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.email = QLineEdit(account)
        self.email.setReadOnly(bool(account))
        self.email.setPlaceholderText("name@gmail.com")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.remember = QCheckBox("Remember in Windows Credential Locker")
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self._submit)
        self.buttons.rejected.connect(self.reject)
        form.addRow("Gmail", self.email)
        form.addRow("Gmail app password", self.password)
        form.addRow(self.remember)
        form.addRow(self.feedback)
        form.addRow(self.buttons)
        (self.password if account else self.email).setFocus()

    def show_failure(self, message: str) -> None:
        self._set_submitting(False)
        self._show_feedback(message)
        self.password.setFocus()

    def _submit(self) -> None:
        address = self.email.text().strip().lower()
        password = self.password.text().replace(" ", "")
        try:
            valid = parse_recipients(address) == (address,)
        except ValueError:
            valid = False
        if not valid:
            self._show_feedback("Enter a Gmail email address.")
            self.email.setFocus()
            return
        if not password or not password.isascii() or not password.isalnum():
            self.show_failure("Enter a Gmail app password.")
            return

        self.password.clear()
        self._set_submitting(True)
        self._show_feedback("Signing in to Gmail…")
        self.sign_in_requested.emit(Access(address, password, self.remember.isChecked()))

    def _set_submitting(self, submitting: bool) -> None:
        self.email.setEnabled(not submitting)
        self.password.setEnabled(not submitting)
        self.remember.setEnabled(not submitting)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not submitting)

    def _show_feedback(self, message: str) -> None:
        self.feedback.setText(message)
        self.feedback.show()
