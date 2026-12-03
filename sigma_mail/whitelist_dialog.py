"""Manage the list of trusted sender addresses."""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class WhitelistDialog(QDialog):
    add_requested = pyqtSignal(str)
    remove_requested = pyqtSignal(str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sender whitelist")
        self.resize(470, 340)
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(9)
        layout.addWidget(QLabel("Whitelisted sender addresses"))

        self.addresses = QListWidget()
        self.addresses.setAccessibleName("Whitelisted sender addresses")
        self.addresses.itemSelectionChanged.connect(self._update_remove)
        layout.addWidget(self.addresses, 1)
        self.empty_notice = QLabel("No senders are whitelisted.")
        layout.addWidget(self.empty_notice)

        entry = QHBoxLayout()
        label = QLabel("Email address")
        self.address_field = QLineEdit()
        self.address_field.setPlaceholderText("name@example.org")
        label.setBuddy(self.address_field)
        self.add_button = QPushButton("Add")
        self.add_button.clicked.connect(
            lambda: self.add_requested.emit(self.address_field.text())
        )
        self.address_field.returnPressed.connect(self.add_button.click)
        entry.addWidget(label)
        entry.addWidget(self.address_field, 1)
        entry.addWidget(self.add_button)
        layout.addLayout(entry)

        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        actions = QHBoxLayout()
        self.remove_button = QPushButton("Remove selected")
        self.remove_button.clicked.connect(self._remove_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for button in (self.add_button, self.remove_button, close):
            button.setAutoDefault(False)
        actions.addWidget(self.remove_button)
        actions.addStretch()
        actions.addWidget(close)
        layout.addLayout(actions)
        self._update_remove()
        self.address_field.setFocus()

    def show_addresses(self, addresses: tuple[str, ...] | None) -> None:
        items = self.addresses.selectedItems()
        selected = items[0].text() if items else None
        self.addresses.clear()
        if addresses is not None:
            self.addresses.addItems(addresses)
            if selected in addresses:
                self.addresses.setCurrentRow(addresses.index(selected))
        self.empty_notice.setVisible(addresses == ())
        self._update_remove()

    def set_busy(self, busy: bool, *, loaded: bool) -> None:
        self._busy = busy or not loaded
        self.addresses.setEnabled(not busy)
        self.address_field.setEnabled(not self._busy)
        self.add_button.setEnabled(not self._busy)
        self._update_remove()

    def _update_remove(self) -> None:
        self.remove_button.setEnabled(
            not self._busy and bool(self.addresses.selectedItems())
        )

    def _remove_selected(self) -> None:
        items = self.addresses.selectedItems()
        if items and not self._busy:
            self.remove_requested.emit(items[0].text())
