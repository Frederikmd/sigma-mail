"""Shared styling for the mailbox, composer and dialogs."""

from PyQt6.QtCore import QEvent, QObject, QPoint, Qt
from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QListWidget,
    QMenu,
    QToolButton,
    QTreeWidget,
    QWidget,
)


class KeyboardActivation(QObject):
    """Activate the focused control with Enter before a dialog default can run."""

    def eventFilter(self, widget: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            return False
        if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            return self._tab_from_popup(event)
        if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return False
        if event.modifiers() not in (
            Qt.KeyboardModifier.NoModifier,
            Qt.KeyboardModifier.KeypadModifier,
        ):
            return False
        button = isinstance(widget, QAbstractButton)
        combo = (
            isinstance(widget, QComboBox)
            and not widget.isEditable()
            and not widget.view().isVisible()
        )
        if not (button or combo) or not widget.hasFocus() or not widget.isEnabled():
            return False
        if kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
            if combo:
                widget.showPopup()
            elif isinstance(widget, QToolButton) and widget.menu() is not None:
                widget.menu().popup(widget.mapToGlobal(QPoint(0, widget.height())))
            else:
                widget.click()
        event.accept()
        return True

    @staticmethod
    def _tab_from_popup(event) -> bool:
        if event.modifiers() not in (
            Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier
        ):
            return False
        popup = QApplication.activePopupWidget()
        if popup is None:
            return False
        owner = popup.parentWidget()
        if not isinstance(owner, (QComboBox, QToolButton)):
            return False
        if isinstance(owner, QToolButton) and (
            not isinstance(popup, QMenu) or owner.menu() is not popup
        ):
            return False
        if event.type() == QEvent.Type.KeyPress:
            forward = (
                event.key() == Qt.Key.Key_Tab
                and event.modifiers() != Qt.KeyboardModifier.ShiftModifier
            )
            if isinstance(owner, QComboBox):
                row = owner.view().currentIndex().row()
                owner.hidePopup()
                if row >= 0:
                    owner.setCurrentIndex(row)
            else:
                popup.hide()
            owner.setFocus()
            owner.focusNextPrevChild(forward)
        event.accept()
        return True


class ClickCursor(QObject):
    """Show the pointing hand only where an enabled control can be used."""

    def eventFilter(self, widget: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.Polish, QEvent.Type.EnabledChange):
            if isinstance(widget, QAbstractButton) or (
                isinstance(widget, QComboBox) and not widget.isEditable()
            ):
                if widget.isEnabled():
                    widget.setCursor(Qt.CursorShape.PointingHandCursor)
                else:
                    widget.unsetCursor()
            elif isinstance(widget, (QListWidget, QTreeWidget)):
                widget.viewport().setMouseTracking(True)
                if not widget.isEnabled():
                    widget.viewport().unsetCursor()
        elif kind in (QEvent.Type.Enter, QEvent.Type.MouseMove, QEvent.Type.Leave):
            if isinstance(widget, QWidget):
                view = widget.parentWidget()
                if (
                    isinstance(view, (QListWidget, QTreeWidget))
                    and widget is view.viewport()
                ):
                    self._update_row_cursor(view, widget, event)
        return False

    @staticmethod
    def _update_row_cursor(view, viewport, event) -> None:
        cursor = Qt.CursorShape.ArrowCursor
        if view.isEnabled() and event.type() != QEvent.Type.Leave:
            index = view.indexAt(event.position().toPoint())
            selectable = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if index.isValid() and index.flags() & selectable == selectable:
                cursor = Qt.CursorShape.PointingHandCursor
        if viewport.cursor().shape() != cursor:
            if cursor == Qt.CursorShape.ArrowCursor:
                viewport.unsetCursor()
            else:
                viewport.setCursor(cursor)


def apply_appearance(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    palette = app.palette()
    colors = {
        QPalette.ColorRole.Window: "#eef2f6",
        QPalette.ColorRole.WindowText: "#17283b",
        QPalette.ColorRole.Base: "#ffffff",
        QPalette.ColorRole.AlternateBase: "#f3f6fa",
        QPalette.ColorRole.Text: "#17283b",
        QPalette.ColorRole.PlaceholderText: "#536479",
        QPalette.ColorRole.Button: "#ffffff",
        QPalette.ColorRole.ButtonText: "#17283b",
        QPalette.ColorRole.Highlight: "#cfe3f6",
        QPalette.ColorRole.HighlightedText: "#102e4f",
        QPalette.ColorRole.ToolTipBase: "#ffffff",
        QPalette.ColorRole.ToolTipText: "#17283b",
    }
    for role, color in colors.items():
        palette.setColor(role, QColor(color))
    for role in (
        QPalette.ColorRole.Text,
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#59697c"))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)
    app.installEventFilter(ClickCursor(app))
    app.installEventFilter(KeyboardActivation(app))


STYLESHEET = """
QToolBar {
    background: #ffffff;
    border: 0;
    border-bottom: 1px solid #bfcbd7;
    padding: 7px 12px;
    spacing: 6px;
}
QFrame[mailPane="true"] {
    background: #ffffff;
    border: 1px solid #c3ceda;
    border-radius: 6px;
}
QSplitter::handle { background: #d7dfe8; }
QSplitter::handle:hover { background: #91a8bf; }

QLabel[muted="true"] { color: #45596f; }
QLabel[validationError="true"] { color: #8a241f; }
QLabel[spamIndicator="true"] { color: #8a241f; font-weight: 600; }
QLabel[whitelistCheck="true"] { color: #237345; font-weight: 700; }

QPushButton, QToolButton {
    background: #ffffff;
    border: 1px solid #8496a9;
    border-radius: 4px;
    min-height: 24px;
    padding: 3px 9px;
}
QPushButton:enabled:hover, QToolButton:enabled:hover { background: #e3effb; }
QPushButton:enabled:hover:!focus, QToolButton:enabled:hover:!focus {
    border-color: #51779c;
}
QPushButton:enabled:pressed, QToolButton:enabled:pressed { background: #d0e3f6; }
QPushButton[primary="true"], QToolButton[primary="true"], QPushButton:default {
    background: #244e75;
    border-color: #244e75;
    color: #ffffff;
}
QPushButton[primary="true"]:enabled:hover, QToolButton[primary="true"]:enabled:hover,
QPushButton:default:enabled:hover { background: #34668f; }
QPushButton:disabled, QToolButton:disabled {
    background: #e9eef4;
    border-color: #c3ceda;
    color: #536479;
}
QToolButton[spamControl="flag"]:enabled {
    background: #fff5f1;
    color: #842b26;
}
QToolButton[spamControl="flag"]:enabled:hover { background: #f9e6df; }
QPushButton[spamControl="restore"]:enabled, QToolButton[spamControl="restore"]:enabled {
    background: #edf5fc;
    color: #244e75;
}
QPushButton[spamControl="restore"]:enabled:hover,
QToolButton[spamControl="restore"]:enabled:hover { background: #dbeafb; }

QLineEdit, QPlainTextEdit, QListWidget, QTreeWidget {
    background: #ffffff;
    border: 1px solid #8496a9;
    border-radius: 4px;
}
QLineEdit { min-height: 24px; padding: 3px 7px; }
QComboBox { min-height: 30px; }
QComboBox:enabled:hover { background-color: #e3effb; }
QCheckBox:enabled:hover { color: #244e75; }
QLineEdit:disabled, QPlainTextEdit:disabled {
    background: #e9eef4;
}
QLineEdit:focus, QPlainTextEdit:focus, QListWidget:focus, QTreeWidget:focus,
QPushButton:focus, QToolButton:focus, QComboBox:focus {
    border: 2px solid #086898;
}
QLineEdit:focus { padding: 2px 6px; }
QPushButton:focus, QToolButton:focus { padding: 2px 8px; }
QPushButton[primary="true"]:focus, QToolButton[primary="true"]:focus,
QPushButton:default:focus { border-color: #83cfff; }
QPushButton[readingAction="true"], QToolButton[readingAction="true"] {
    padding: 3px 4px;
}
QPushButton[readingAction="true"]:focus, QToolButton[readingAction="true"]:focus {
    padding: 2px 3px;
}
QListWidget::item, QTreeWidget::item { padding: 7px 6px; }
QListWidget[folderSidebar="true"]::item { padding: 4px 6px; }
QListWidget::item:enabled:hover:!selected, QTreeWidget::item:enabled:hover:!selected {
    background: #e3effb;
}
QHeaderView::section {
    background: #edf2f7;
    color: #30475f;
    border: 0;
    border-right: 1px solid #c3ceda;
    border-bottom: 1px solid #c3ceda;
    padding: 6px 5px;
    font-weight: 600;
}
QStatusBar { background: #eef2f6; }
QStatusBar::item { border: 0; }
"""
