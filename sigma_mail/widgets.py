"""Mailbox presentation: supplied data in, stable IDs out; no storage access."""

from PyQt6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QRect,
    QSize,
    Qt,
    QSignalBlocker,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QAction, QCloseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QHBoxLayout,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .models import (
    AvailableContent,
    ContentResult,
    Folder,
    MessageSummary,
    MissingContent,
    StorageFailure,
)


class FolderItemDelegate(QStyledItemDelegate):
    """Give wrapped folder names and counts enough height at the current width."""

    def __init__(self, view: QListWidget) -> None:
        super().__init__(view)
        view.viewport().installEventFilter(self)

    def eventFilter(self, widget, event) -> bool:
        if event.type() == QEvent.Type.Resize and widget is self.parent().viewport():
            self.parent().scheduleDelayedItemsLayout()
        return super().eventFilter(widget, event)

    def sizeHint(self, option, index) -> QSize:
        view = self.parent()
        measure = QStyleOptionViewItem(option)
        self.initStyleOption(measure, index)
        line_height = measure.fontMetrics.height()
        measure.rect = QRect(0, 0, view.viewport().width(), line_height)
        style = view.style()
        text_rect = style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemText, measure, view
        )
        margin = style.pixelMetric(
            QStyle.PixelMetric.PM_FocusFrameHMargin, measure, view
        )
        text_width = max(1, text_rect.width() - 2 * (margin + 1))
        bounds = measure.fontMetrics.boundingRect(
            QRect(0, 0, text_width, 0), Qt.TextFlag.TextWordWrap, measure.text
        )
        # The base hint supplies the style's padding; count wrapped lines only once.
        measure.features &= ~QStyleOptionViewItem.ViewItemFeature.WrapText
        base_height = super().sizeHint(measure, index).height()
        return QSize(1, base_height + max(0, bounds.height() - line_height))


class MessageList(QTreeWidget):
    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason):
            self._select_current_row()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._select_current_row()
        super().keyPressEvent(event)

    def _select_current_row(self) -> None:
        if self.selectedItems():
            return
        item = self.currentItem() or self.topLevelItem(0)
        if item is not None:
            self.setCurrentItem(
                item, 0,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )


class MailboxWindow(QMainWindow):
    folder_selected = pyqtSignal(object)
    message_selected = pyqtSignal(object)
    new_requested = pyqtSignal()
    reply_requested = pyqtSignal()
    forward_requested = pyqtSignal()
    edit_draft_requested = pyqtSignal()
    delete_draft_requested = pyqtSignal()
    search_requested = pyqtSignal(str)
    clear_search_requested = pyqtSignal()
    cancel_search_requested = pyqtSignal()
    simulation_changed = pyqtSignal(bool)
    close_requested = pyqtSignal(object)
    move_requested = pyqtSignal()
    delete_requested = pyqtSignal()
    new_folder_requested = pyqtSignal()
    toggle_read_requested = pyqtSignal()
    set_read_requested = pyqtSignal(bool)

    def __init__(self, *, demo: bool = True) -> None:
        super().__init__()
        self._demo = demo
        self.setWindowTitle("Σ Mail - Fictional demo" if demo else "Σ Mail - Gmail")
        self.resize(1240, 780)
        self.setMinimumSize(940, 640)

        self.folders = QListWidget()
        self.folders.setProperty("folderSidebar", True)
        self.folders.setAccessibleName("Folders")
        self.folders.setMinimumWidth(180)
        self.folders.setWordWrap(True)
        self.folders.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.folders.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.folders.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.folders.setItemDelegate(FolderItemDelegate(self.folders))
        self.folders.currentItemChanged.connect(self._folder_changed)

        self.messages = MessageList()
        self.messages.setAccessibleName("Messages")
        self.messages.setHeaderLabels(["Sender / status", "Subject", "Date"])
        self.messages.setRootIsDecorated(False)
        self.messages.setItemsExpandable(False)
        self.messages.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
            if demo
            else QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.messages.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.messages.setAllColumnsShowFocus(True)
        self.messages.setAlternatingRowColors(True)
        self.messages.setMinimumWidth(326)
        self.messages.setColumnWidth(0, 177)
        self.messages.header().setStretchLastSection(False)
        self.messages.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.messages.header().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.messages.currentItemChanged.connect(self._message_changed)
        self.messages.itemActivated.connect(
            lambda item, column: self.edit_draft_requested.emit()
        )

        self.list_state = self._plain_label("")
        self.list_state.setProperty("muted", True)
        self._unselected_list_state = ""
        self._cache_coverage = ""
        self.messages.itemSelectionChanged.connect(self._update_message_list_state)
        self.subject = self._plain_label("No message selected")
        subject_font = self.subject.font()
        subject_font.setPointSize(16)
        subject_font.setBold(True)
        self.subject.setFont(subject_font)
        self.headers = self._plain_label("")
        self.headers.setProperty("muted", True)
        self.spam_indicator = self._plain_label("")
        self.spam_indicator.setProperty("spamIndicator", True)
        self.content_state = self._plain_label("")
        self.content_state.setProperty("muted", True)
        self.body = QPlainTextEdit()
        self.body.setAccessibleName("Message body")
        self.body.setReadOnly(True)
        self.body.setTabChangesFocus(True)
        self.body.setMinimumWidth(294)
        self.body.document().setDocumentMargin(11)

        self._add_actions()
        self.new_folder_button = self._action_button(self.new_folder_action)
        folder_pane = self._pane(
            "Folders", self.folders, heading_control=self.new_folder_button
        )
        message_pane = self._pane("Messages", self.list_state, self.messages)
        reading_actions = self._reading_controls()
        self.mailbox_action_status = self._plain_label("")
        self.mailbox_action_status.hide()
        self._mailbox_status_timer = QTimer(self)
        self._mailbox_status_timer.setSingleShot(True)
        self._mailbox_status_timer.setInterval(8000)
        self._mailbox_status_timer.timeout.connect(lambda: self.show_mailbox_action_status(""))
        sender_info = () if demo else (self._sender_controls(),)
        reading_pane = self._pane(
            "Reading pane",
            self.subject,
            *sender_info,
            self.headers,
            self.spam_indicator,
            self.content_state,
            self.body,
            reading_actions,
            self.mailbox_action_status,
        )
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(7)
        self.splitter.addWidget(folder_pane)
        self.splitter.addWidget(message_pane)
        self.splitter.addWidget(reading_pane)
        self.splitter.setSizes([248, 488, 476])
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 2)
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(14, 9, 14, 8)
        layout.setSpacing(9)
        self.demo_status = self._plain_label(
            "Demo · No account connected · Changes reset on exit."
            if demo
            else "Opening local Inbox cache…"
        )
        self.demo_status.setProperty("muted", True)
        if demo:
            layout.addWidget(self.demo_status)
        else:
            connection = QHBoxLayout()
            connection.setSpacing(6)
            self.connection_dot = QLabel("●")
            connection.addWidget(self.connection_dot)
            connection.addWidget(self.demo_status, 1)
            layout.addLayout(connection)
            self.show_connection(False, "")
        search_controls = self._search_controls()
        simulation_controls = self._simulation_controls()
        layout.addWidget(search_controls)
        layout.addWidget(simulation_controls)
        if not demo:
            simulation_controls.hide()
            self.new_action.setEnabled(False)
            self.refresh_action.setToolTip(
                "Refresh folders and download mail from Gmail."
            )
        layout.addWidget(self.splitter, 1)
        self.setCentralWidget(central)

        self.statusBar().setSizeGripEnabled(True)
        self.action_status = self._plain_label("")
        self.statusBar().addWidget(self.action_status, 1)
        self.action_status.hide()
        self.spam_status = self._plain_label("")
        self.statusBar().addPermanentWidget(self.spam_status)
        self.spam_status.hide()
        self._set_tab_order()
        self.show_no_selection()
        self.show_simulation(False)

    def _set_tab_order(self) -> None:
        toolbar = self.findChild(QToolBar)
        toolbar_buttons = [toolbar.widgetForAction(action) for action in toolbar.actions()]
        for button in toolbar_buttons:
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        search_mode = () if self._demo else (self.search_mode,)
        cancel_search = () if self._demo else (self.cancel_search_button,)
        simulation = (self.simulation,) if self._demo else ()
        whitelist_button = () if self._demo else (self.whitelist_sender_button,)
        delete_draft_button = () if self._demo else (self.delete_draft_button,)
        tab_order = (
            *toolbar_buttons,
            *search_mode,
            self.search_input,
            self.search_button,
            *cancel_search,
            self.clear_search_button,
            *simulation,
            self.new_folder_button,
            self.folders,
            self.messages,
            *whitelist_button,
            self.body,
            *self.message_action_buttons,
            self.open_draft_button,
            *delete_draft_button,
            *self.spam_action_buttons,
        )
        for first, second in zip(tab_order, tab_order[1:]):
            QWidget.setTabOrder(first, second)

    def _add_actions(self) -> None:
        toolbar = QToolBar("Mail actions")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        self.new_action = toolbar.addAction("Write email")
        toolbar.widgetForAction(self.new_action).setProperty("primary", True)
        self.new_action.setShortcut("Ctrl+N")
        self.new_action.triggered.connect(lambda: self.new_requested.emit())
        self.refresh_action = toolbar.addAction("Refresh")
        self.refresh_action.setEnabled(False)
        self.refresh_action.setToolTip(
            "Real refresh is not implemented; no account connected."
        )
        actions = [self.new_action, self.refresh_action]
        if not self._demo:
            self.manage_templates_action = toolbar.addAction("Templates")
            actions.append(self.manage_templates_action)
        for action in actions:
            button = toolbar.widgetForAction(action)
            if isinstance(button, QToolButton):
                button.setAutoRaise(False)

        self.reply_action = QAction("Reply", self)
        self.reply_action.triggered.connect(lambda: self.reply_requested.emit())
        self.forward_action = QAction("Forward", self)
        self.forward_action.triggered.connect(lambda: self.forward_requested.emit())
        self.edit_draft_action = QAction("Open draft", self)
        self.edit_draft_action.triggered.connect(
            lambda: self.edit_draft_requested.emit()
        )
        if not self._demo:
            self.delete_draft_action = QAction("Delete draft", self)
            self.delete_draft_action.triggered.connect(
                lambda: self.delete_draft_requested.emit()
            )
        self.move_action = QAction("Move", self)
        self.move_action.triggered.connect(lambda: self.move_requested.emit())
        self.delete_action = QAction(
            "Delete to Trash" if self._demo else "Move to Trash", self
        )
        self.delete_action.triggered.connect(lambda: self.delete_requested.emit())
        self.new_folder_action = QAction("New folder", self)
        self.new_folder_action.triggered.connect(
            lambda: self.new_folder_requested.emit()
        )
        self.mark_read_action = QAction(
            "Mark read" if self._demo else "Mark as read", self
        )
        self.mark_unread_action = QAction("Mark as unread", self)
        self.mark_unread_action.setEnabled(False)
        if not self._demo:
            self.mark_spam_action = QAction("Mark as spam", self)
            self.mark_not_spam_action = QAction("Mark as not spam", self)
            for action in (self.mark_spam_action, self.mark_not_spam_action):
                action.setToolTip(
                    "Change the spam decision in Σ Mail. The Gmail folder is unchanged."
                )
            self.mark_spam_action.setEnabled(False)
            self.mark_not_spam_action.setEnabled(False)
        if self._demo:
            self.mark_read_action.triggered.connect(
                lambda: self.toggle_read_requested.emit()
            )
        else:
            self.mark_read_action.triggered.connect(
                lambda: self.set_read_requested.emit(True)
            )
            self.mark_unread_action.triggered.connect(
                lambda: self.set_read_requested.emit(False)
            )
        self.provider_actions = [
            self.refresh_action,
            self.move_action,
            self.delete_action,
            self.new_folder_action,
            self.mark_read_action,
        ]
        self.set_mailbox_actions(False, False, False, False)

    @staticmethod
    def _action_button(action: QAction) -> QToolButton:
        button = QToolButton()
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        button.setAutoRaise(False)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setDefaultAction(action)
        return button

    def _reading_controls(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        actions = (
            self.reply_action,
            self.forward_action,
            self.mark_read_action,
            self.move_action,
            self.delete_action,
        )
        if not self._demo:
            actions = (
                self.reply_action,
                self.forward_action,
                self.move_action,
                self.mark_read_action,
                self.mark_unread_action,
                self.delete_action,
            )
        self.message_action_buttons = tuple(
            self._action_button(action) for action in actions
        )
        self.open_draft_button = self._action_button(self.edit_draft_action)
        buttons = (*self.message_action_buttons, self.open_draft_button)
        if not self._demo:
            self.delete_draft_button = self._action_button(self.delete_draft_action)
            buttons += (self.delete_draft_button,)
        self.spam_action_buttons = (
            ()
            if self._demo
            else (
                self._action_button(self.mark_spam_action),
                self._action_button(self.mark_not_spam_action),
            )
        )
        rows = (buttons[:3], buttons[3:])
        if self.spam_action_buttons:
            mark_spam, mark_not_spam = self.spam_action_buttons
            mark_spam.setProperty("spamControl", "flag")
            mark_not_spam.setProperty("spamControl", "restore")
            rows += (self.spam_action_buttons,)
        for row in rows:
            row_layout = QHBoxLayout()
            row_layout.setSpacing(6 if self._demo else 4)
            for button in row:
                if not self._demo:
                    button.setProperty("readingAction", True)
                    button.setMinimumWidth(button.sizeHint().width())
                row_layout.addWidget(button)
            row_layout.addStretch()
            layout.addLayout(row_layout)
        return panel

    def _sender_controls(self) -> QWidget:
        panel = QWidget()
        row = QHBoxLayout(panel)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.sender_line = self._plain_label("")
        self.sender_line.setProperty("muted", True)
        self.sender_line.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.whitelist_sender_button = QPushButton("Add sender to whitelist")
        self.whitelist_sender_button.setProperty("spamControl", "restore")
        self.whitelist_sender_button.setProperty("readingAction", True)
        self.whitelist_sender_button.setToolTip(
            "Add the selected sender address to the local whitelist."
        )
        self.whitelist_check = QLabel("✓")
        self.whitelist_check.setProperty("whitelistCheck", True)
        self.whitelist_check.setAccessibleName("Sender whitelisted")
        self.whitelist_check.setToolTip("Sender whitelisted")
        row.addWidget(self.whitelist_check, alignment=Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.sender_line, 1)
        row.addWidget(self.whitelist_sender_button, alignment=Qt.AlignmentFlag.AlignTop)
        return panel

    def set_sender_whitelist_state(self, *, can_add: bool, already_added: bool) -> None:
        self.whitelist_sender_button.setEnabled(can_add)
        self.whitelist_sender_button.setVisible(not already_added)
        self.whitelist_check.setVisible(already_added)

    def _show_draft_controls(self, is_draft: bool) -> None:
        self.edit_draft_action.setEnabled(is_draft)
        self.open_draft_button.setVisible(is_draft)
        if not self._demo:
            self.delete_draft_action.setEnabled(False)
            self.delete_draft_button.setVisible(is_draft)
        for button in self.message_action_buttons:
            button.setVisible(not is_draft)

    def _search_controls(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        layout.addLayout(row)
        label = QLabel("Search mail")
        self.search_input = QLineEdit()
        self.search_input.setAccessibleName("Search mail")
        self.search_input.setPlaceholderText("Search downloaded mail")
        self.search_input.setToolTip(
            "Case-insensitive literal search of downloaded headers and available bodies.\n"
            "Includes simulated Sent copies. Excludes drafts. No advanced syntax or regex."
        )
        label.setToolTip(self.search_input.toolTip())
        label.setBuddy(self.search_input)
        self.search_button = QPushButton("Search")
        self.search_button.setProperty("primary", True)
        self.search_button.clicked.connect(self._request_search)
        self.search_input.returnPressed.connect(self._request_search)
        self.clear_search_button = QPushButton("Clear")
        self.clear_search_button.clicked.connect(
            lambda: self.clear_search_requested.emit()
        )
        row.addWidget(label)
        if not self._demo:
            self.search_mode = QComboBox()
            self.search_mode.setAccessibleName("Search mode")
            self.search_mode.addItems(["Basic", "Advanced"])
            row.addWidget(self.search_mode)
            self.search_input.setToolTip(
                'Basic matches literal text. Advanced example: sender:"alice" AND body:/meeting.*/'
            )
            label.setToolTip(self.search_input.toolTip())
        row.addWidget(self.search_input, 1)
        row.addWidget(self.search_button)
        if not self._demo:
            self.cancel_search_button = QPushButton("Cancel search")
            self.cancel_search_button.setEnabled(False)
            self.cancel_search_button.clicked.connect(self.cancel_search_requested.emit)
            row.addWidget(self.cancel_search_button)
            self.search_status = self._plain_label("")
            self.search_status.setProperty("muted", True)
            layout.addWidget(self.search_status)
            self.show_search_status("")
            self.search_button.setEnabled(False)
        row.addWidget(self.clear_search_button)
        return panel

    def show_search_status(self, message: str, *, running: bool = False) -> None:
        scope = "Search covers cached mail, including Sent. Body search uses downloaded text."
        self.search_status.setText(f"{message} {scope}" if message else scope)
        self.cancel_search_button.setEnabled(running)

    def _simulation_controls(self) -> QWidget:
        panel = QWidget()
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel("Connection preview")
        self.simulation = QComboBox()
        self.simulation.setAccessibleName("Connection preview")
        self.simulation.addItem("Simulated online", False)
        self.simulation.addItem("Simulated offline", True)
        label.setBuddy(self.simulation)
        self.simulation.currentIndexChanged.connect(
            lambda index: self.simulation_changed.emit(self.simulation.itemData(index))
        )
        self.simulation_status = self._plain_label(
            "Offline: You can read downloaded mail and edit drafts. "
            "Sending and folder changes require a connection."
        )
        self.simulation_status.setProperty("muted", True)
        layout.addWidget(label)
        layout.addWidget(self.simulation)
        layout.addWidget(self.simulation_status, 1)
        layout.addStretch()
        return panel

    def show_simulation(self, offline: bool) -> None:
        self.simulation_status.setVisible(offline)

    def set_mailbox_actions(
        self, online: bool, ordinary_selected: bool, can_trash: bool, is_read: bool
    ) -> None:
        self.new_folder_action.setEnabled(online)
        self.move_action.setEnabled(online and ordinary_selected)
        self.mark_read_action.setEnabled(online and ordinary_selected)
        self.delete_action.setEnabled(online and ordinary_selected and can_trash)
        if self._demo:
            self.mark_read_action.setText("Mark unread" if is_read else "Mark read")
        for action in (
            self.move_action,
            self.delete_action,
            self.new_folder_action,
            self.mark_read_action,
        ):
            action.setToolTip(
                "Simulated action; changes last for this session only."
                if online
                else "Requires simulated online mode."
            )
        if online and ordinary_selected and not can_trash:
            self.delete_action.setToolTip(
                "Already in Trash. Permanent deletion is unavailable."
            )

    def show_action_status(self, text: str) -> None:
        self.action_status.setText(text)
        self.action_status.setVisible(bool(text))

    def show_mailbox_action_status(self, text: str, *, briefly: bool = False) -> None:
        self._mailbox_status_timer.stop()
        self.mailbox_action_status.setText(text)
        self.mailbox_action_status.setToolTip(text)
        self.mailbox_action_status.setVisible(bool(text))
        if briefly and text:
            self._mailbox_status_timer.start()

    def show_spam_status(self, text: str) -> None:
        self.spam_status.setText(text)
        self.spam_status.setVisible(bool(text))

    def add_connect_action(self) -> QAction:
        action = QAction("Connect to Gmail", self)
        toolbar = self.findChild(QToolBar)
        toolbar.insertAction(self.refresh_action, action)
        button = toolbar.widgetForAction(action)
        if isinstance(button, QToolButton):
            button.setAutoRaise(False)
        return action

    def add_account_actions(self) -> tuple[QAction, QAction]:
        toolbar = self.findChild(QToolBar)
        button = QToolButton(toolbar)
        button.setText("Account")
        button.setAutoRaise(False)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(button)
        menu.setToolTipsVisible(True)
        disconnect = menu.addAction("Disconnect from Gmail")
        disconnect.setToolTip("Stay offline and keep local data and the saved password.")
        remove = menu.addAction("Remove account from this device")
        button.setMenu(menu)
        toolbar.addWidget(button)
        return disconnect, remove

    def add_whitelist_action(self) -> QAction:
        toolbar = self.findChild(QToolBar)
        action = toolbar.addAction("Sender whitelist")
        self._set_tab_order()
        return action

    def show_connection(self, online: bool, account: str) -> None:
        state = "Gmail online" if online else "Offline"
        self.demo_status.setText(f"{state} · {account}" if account else state)
        colour = "#187047" if online else "#ae362f"
        self.connection_dot.setStyleSheet(f"color: {colour}")
        help_text = "Select Refresh to check Gmail for updates."
        self.demo_status.setToolTip(help_text)
        self.connection_dot.setToolTip(help_text)

    def confirm_account_removal(self, account: str) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Remove account from this device")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"Remove {account} from this device?")
        dialog.setInformativeText(
            "This removes the saved password, downloaded mail, local Sent records, "
            "drafts, templates, sender whitelist entries and local spam decisions. "
            "Drafts, templates and whitelist entries stored only on this device "
            "cannot be restored from Gmail. Messages in Gmail stay as they are."
        )
        remove = dialog.addButton("Remove account", QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is remove

    def confirm_draft_deletion(self, subject: str) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Delete draft")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"Delete “{subject or '(No subject)'}”?")
        dialog.setInformativeText("This permanently deletes the draft from this device.")
        delete = dialog.addButton("Delete draft", QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is delete

    def choose_move_destination(
        self, folders: tuple[Folder, ...], current_folder_id: str | None
    ) -> str | None:
        dialog = QDialog(self)
        dialog.setWindowTitle(
            "Move message (simulated)" if self._demo else "Move messages"
        )
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(9)
        label = self._plain_label(
            "Choose a destination folder. Drafts is not a destination."
            if self._demo
            else "Choose a destination Gmail folder."
        )
        layout.addWidget(label)
        choice = QComboBox()
        choice.setAccessibleName("Destination folder")
        for folder in folders:
            choice.addItem(folder.name, folder.id)
        index = choice.findData(current_folder_id)
        if index >= 0:
            choice.setCurrentIndex(index)
        layout.addWidget(choice)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return choice.currentData()
        return None

    def prompt_folder_name(self) -> str | None:
        name, accepted = QInputDialog.getText(
            self,
            "New folder (simulated)" if self._demo else "New folder",
            "Flat folder name:",
        )
        return name if accepted else None

    def _request_search(self) -> None:
        self.search_requested.emit(self.search_input.text())

    def show_search_results(
        self,
        messages: tuple[MessageSummary, ...],
        query: str,
        *,
        missing_bodies: int = 0,
    ) -> None:
        with QSignalBlocker(self.folders):
            self.folders.setCurrentRow(-1)
        self.show_messages(messages, False, query=query, missing_bodies=missing_bodies)

    def select_message(self, message_id: str) -> None:
        for row in range(self.messages.topLevelItemCount()):
            item = self.messages.topLevelItem(row)
            if item.data(0, Qt.ItemDataRole.UserRole) == message_id:
                self.messages.setCurrentItem(item)
                return

    def restore_message_selection(self, selected_ids: set[str]) -> None:
        with QSignalBlocker(self.messages):
            first = None
            for row in range(self.messages.topLevelItemCount()):
                item = self.messages.topLevelItem(row)
                if item.data(0, Qt.ItemDataRole.UserRole) in selected_ids:
                    if first is None:
                        first = item
                    item.setSelected(True)
            if first is not None:
                self.messages.setCurrentItem(
                    first, 0, QItemSelectionModel.SelectionFlag.NoUpdate
                )
        self._update_message_list_state()

    @staticmethod
    def _plain_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        # Header labels should not insert extra stops into the main tab order.
        label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return label

    @staticmethod
    def _pane(
        title: str, *widgets: QWidget, heading_control: QWidget | None = None
    ) -> QWidget:
        pane = QFrame()
        pane.setProperty("mailPane", True)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(11, 9, 11, 11)
        layout.setSpacing(8)
        heading = QLabel(title)
        font = heading.font()
        font.setPointSize(11)
        font.setBold(True)
        heading.setFont(font)
        heading_row = QHBoxLayout()
        heading_row.setSpacing(6)
        heading_row.addWidget(heading, 1)
        if heading_control is not None:
            heading_row.addWidget(heading_control)
        layout.addLayout(heading_row)
        for widget in widgets:
            layout.addWidget(widget)
        return pane

    def show_folders(
        self,
        folders: tuple[Folder, ...],
        counts: dict[str, tuple[int, int]] | None = None,
        *,
        gmail_folders: tuple[Folder, ...] = (),
    ) -> None:
        self.folders.clear()
        hints = {
            "sent": "Downloaded Gmail Sent mail and submissions made through Σ Mail.",
            "spam": "Mail marked as Spam in Σ Mail.",
            "review": "Downloaded mail without a spam decision.",
        }
        sections = (("", folders),)
        if gmail_folders:
            sections = (("Standard folders", folders), ("Gmail folders", gmail_folders))
        for heading, entries in sections:
            if heading:
                label = QListWidgetItem(heading)
                label.setFlags(Qt.ItemFlag.NoItemFlags)
                font = self.folders.font()
                font.setBold(True)
                label.setFont(font)
                self.folders.addItem(label)
            for folder in entries:
                text = folder.name
                if counts is not None:
                    total, unread = counts[folder.id]
                    text = f"{folder.name} ({total}; {unread} unread)"
                if not folder.provider_present:
                    text += " · Cached only"
                item = QListWidgetItem(text)
                item.setToolTip(hints.get(folder.id, text) if not self._demo else text)
                item.setData(Qt.ItemDataRole.UserRole, folder.id)
                self.folders.addItem(item)

    def select_folder(self, folder_id: str) -> None:
        for row in range(self.folders.count()):
            item = self.folders.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == folder_id:
                self.folders.setCurrentItem(item)
                return

    def show_messages(
        self,
        messages: tuple[MessageSummary, ...],
        folder_selected: bool,
        *,
        query: str | None = None,
        missing_bodies: int = 0,
    ) -> None:
        self.messages.clear()
        unread_font = self.messages.font()
        unread_font.setBold(True)
        for message in messages:
            status = "[Read]" if message.is_read else "[Unread]"
            if message.is_draft:
                status = "[Outcome unknown]" if message.submission_locked else "[Draft]"
            elif message.is_simulated_submission:
                status = "[Simulated Sent] " + status
            elif not message.provider_present:
                status = "[Cached only]"
            item = QTreeWidgetItem(
                [
                    f"{status} {message.sender}",
                    message.subject,
                    message.date.strftime("%d %b %H:%M"),
                ]
            )
            item.setData(0, Qt.ItemDataRole.UserRole, message.id)
            if not message.is_read and not message.is_draft:
                item.setFont(0, unread_font)
                item.setFont(1, unread_font)
            for column in range(3):
                item.setToolTip(column, item.text(column))
            self.messages.addTopLevelItem(item)

        if query is not None and messages:
            state = f"{len(messages)} results in downloaded mail for “{query}”"
        elif query is not None:
            state = f"No results in downloaded mail for “{query}”."
        elif messages:
            state = self._message_count_text()
        elif folder_selected:
            state = "This folder is empty."
        else:
            state = "No folder selected."
        if messages:
            state += " · Select one to read"
        self._unselected_list_state = state
        self._cache_coverage = ""
        if missing_bodies:
            noun = "message has" if missing_bodies == 1 else "messages have"
            self._cache_coverage = f" · Incomplete cache: {missing_bodies} cached {noun} no body to search."
        self._update_message_list_state()

    def _message_count_text(self) -> str:
        count = self.messages.topLevelItemCount()
        noun = "message" if count == 1 else "messages"
        return f"{count} {noun}"

    def _update_message_list_state(self) -> None:
        if self.messages.selectedItems():
            state = self._message_count_text()
        else:
            state = self._unselected_list_state
        self.list_state.setText(state + self._cache_coverage)

    def show_no_selection(self) -> None:
        self.subject.setText("No message selected")
        self.headers.clear()
        self.headers.hide()
        if not self._demo:
            self.sender_line.clear()
            self.sender_line.setToolTip("")
            self.set_sender_whitelist_state(can_add=False, already_added=False)
        self.spam_indicator.hide()
        self.show_content_status("Select a message to display its headers and body.")
        self.body.clear()
        self.reply_action.setEnabled(False)
        self.forward_action.setEnabled(False)
        self._show_draft_controls(False)

    def show_message(
        self,
        summary: MessageSummary,
        result: ContentResult | None,
        *,
        spam_source: str | None = None,
        source_notice: str = "",
    ) -> None:
        if isinstance(result, AvailableContent):
            summary = result.headers
        self.subject.setText(summary.subject or "(No subject)")
        sender_line = f"From: {summary.sender}"
        header_lines = [f"To: {', '.join(summary.recipients)}"]
        if self._demo:
            header_lines.insert(0, sender_line)
        else:
            self.sender_line.setText(sender_line)
            self.sender_line.setToolTip(sender_line)
        if summary.cc:
            header_lines.append(f"CC: {', '.join(summary.cc)}")
        if summary.bcc:
            header_lines.append(f"BCC: {', '.join(summary.bcc)}")
        header_lines.append(f"Date: {summary.date.strftime('%d %b %Y, %H:%M %z')}")
        self.headers.setText("\n".join(header_lines))
        self.headers.show()
        spam_text = {
            "manual": "Spam · Marked manually",
            "model": "Spam · Classified",
        }.get(spam_source)
        if spam_text is not None:
            self.spam_indicator.setText(f"⚑  {spam_text}")
            self.spam_indicator.show()
        else:
            self.spam_indicator.hide()
        can_quote = (
            isinstance(result, AvailableContent)
            and result.completeness == "complete"
            and not summary.is_draft
        )
        has_reply_address = bool(summary.reply_to or summary.sender)
        self.reply_action.setEnabled(can_quote and has_reply_address)
        self.forward_action.setEnabled(can_quote)
        for action in (self.reply_action, self.forward_action):
            action.setToolTip("Requires a downloaded message with a complete body.")
        self._show_draft_controls(summary.is_draft)
        self.body.clear()
        notices = []
        if not summary.provider_present:
            notices.append("Cached only · No longer in this Gmail folder.")
        if source_notice:
            notices.append(source_notice)
        if isinstance(result, AvailableContent):
            if result.completeness != "complete":
                notices.append("The downloaded body is incomplete.")
            if not result.text:
                notices.append("Empty body.")
            if summary.is_simulated_submission:
                notices.append("Simulated submission - nothing was sent.")
            self.body.setPlainText(result.text)
        elif isinstance(result, MissingContent):
            notices.append(f"Body unavailable. {result.coverage}")
        elif isinstance(result, StorageFailure):
            notices.append(f"Storage error: {result.reason}")
        elif result is None:
            notices.append("Loading cached body…")
        if (
            not self._demo
            and not summary.is_draft
            and result is not None
            and not can_quote
        ):
            notices.append("Reply and Forward need the full cached body.")
        elif not self._demo and can_quote and not has_reply_address:
            notices.append("Reply needs a cached sender or Reply-To address.")
        self.show_content_status(" ".join(notices))

    def show_content_status(self, text: str) -> None:
        self.content_state.setText(text)
        self.content_state.setVisible(bool(text))

    def _folder_changed(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        folder_id = None
        if current is not None:
            folder_id = current.data(Qt.ItemDataRole.UserRole)
        self.folder_selected.emit(folder_id)

    def _message_changed(
        self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None
    ) -> None:
        message_id = None
        if current is not None:
            message_id = current.data(0, Qt.ItemDataRole.UserRole)
        self.message_selected.emit(message_id)

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        self.close_requested.emit(event)
