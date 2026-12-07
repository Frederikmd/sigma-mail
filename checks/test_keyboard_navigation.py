import os
import unittest
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QToolBar

from sigma_mail.appearance import apply_appearance
from sigma_mail.composer import ComposerWindow
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import Draft, Folder, MailTemplate, MessageSummary
from sigma_mail.template_dialogs import TemplateEditorDialog, TemplateManagerDialog
from sigma_mail.whitelist_dialog import WhitelistDialog
from sigma_mail.widgets import MailboxWindow


class KeyboardNavigationChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])
        apply_appearance(cls.app)

    def show(self, window):
        window.show()
        window.activateWindow()
        self.app.processEvents()
        self.addCleanup(window.hide)

    def test_tab_leaves_template_body_and_enter_keeps_newlines(self):
        template = MailTemplate("template", "Notes", "Subject", "First line")
        dialog = TemplateEditorDialog(None, template, create=True)
        self.show(dialog)
        dialog.body_field.setFocus()
        QTest.keyClick(dialog.body_field, Qt.Key.Key_End)
        QTest.keyClick(dialog.body_field, Qt.Key.Key_Return)
        self.assertEqual(dialog.body_field.toPlainText(), "First line\n")
        QTest.keyClick(dialog.body_field, Qt.Key.Key_Tab)
        self.assertIs(self.app.focusWidget(), dialog.address_field)
        QTest.keyClick(dialog.address_field, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        self.assertIs(self.app.focusWidget(), dialog.body_field)
        self.assertEqual(dialog.body_field.toPlainText(), "First line\n")
        saves = []
        dialog.save_button.clicked.connect(lambda: saves.append(True))
        dialog.save_button.setFocus()
        QTest.keyClick(dialog.save_button, Qt.Key.Key_Return)
        self.assertEqual(saves, [True])

    def test_enter_targets_focused_composer_and_whitelist_buttons(self):
        composer = ComposerWindow(None, demo=False)
        self.show(composer)
        events = []
        composer.send_requested.connect(lambda: events.append("send"))
        composer.save_requested.connect(lambda: events.append("save"))
        composer.save_button.setFocus()
        QTest.keyClick(composer.save_button, Qt.Key.Key_Return)
        composer.send_button.setFocus()
        QTest.keyClick(composer.send_button, Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
        self.assertEqual(events, ["save", "send"])

        dialog = WhitelistDialog(None)
        self.show(dialog)
        dialog.show_addresses(("a@example.org", "b@example.org"))
        removed = []
        dialog.remove_requested.connect(removed.append)
        dialog.addresses.setCurrentRow(0)
        dialog.addresses.setFocus()
        QTest.keyClick(dialog.addresses, Qt.Key.Key_Down)
        QTest.keyClick(dialog.addresses, Qt.Key.Key_Return)
        self.assertEqual(removed, [])
        dialog.remove_button.setFocus()
        QTest.keyClick(dialog.remove_button, Qt.Key.Key_Return)
        self.assertEqual(removed, ["b@example.org"])

    def test_tab_and_enter_traverse_mailbox_controls_and_account_menu(self):
        window = MailboxWindow(demo=False)
        window.add_connect_action()
        disconnect, _ = window.add_account_actions()
        window.add_whitelist_action()
        window.new_action.setEnabled(True)
        window.refresh_action.setEnabled(True)
        self.show(window)
        toolbar = window.findChild(QToolBar)
        buttons = [toolbar.widgetForAction(action) for action in toolbar.actions()]
        buttons[0].setFocus()
        for expected in (*buttons[1:], window.search_mode, window.search_input):
            QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Tab)
            self.assertIs(self.app.focusWidget(), expected)

        refreshed = []
        window.refresh_action.triggered.connect(lambda: refreshed.append(True))
        refresh_button = toolbar.widgetForAction(window.refresh_action)
        refresh_button.setFocus()
        QTest.keyClick(refresh_button, Qt.Key.Key_Return)
        self.assertEqual(refreshed, [True])

        account_button = next(button for button in buttons if button.text() == "Account")
        menu = account_button.menu()
        disconnected = []
        disconnect.triggered.connect(lambda: disconnected.append(True))

        account_button.setFocus()
        QTest.keyClick(account_button, Qt.Key.Key_Return)
        self.assertIs(self.app.activePopupWidget(), menu)
        QTest.keyClick(menu, Qt.Key.Key_Down)
        QTest.keyPress(menu, Qt.Key.Key_Return)
        QTest.keyRelease(account_button, Qt.Key.Key_Return)
        self.assertEqual(disconnected, [True])
        self.assertFalse(menu.isVisible())

        window.activateWindow()
        self.app.processEvents()
        account_button.setFocus()
        QTest.keyClick(account_button, Qt.Key.Key_Return)
        QTest.keyClick(menu, Qt.Key.Key_Down)
        QTest.keyClick(menu, Qt.Key.Key_Tab)
        self.assertFalse(menu.isVisible())
        self.assertEqual(disconnected, [True])
        self.assertIs(self.app.focusWidget(), buttons[-1])

        window.search_mode.setFocus()
        QTest.keyClick(window.search_mode, Qt.Key.Key_Return)
        self.assertTrue(window.search_mode.view().isVisible())
        QTest.keyClick(window.search_mode.view(), Qt.Key.Key_Down)
        QTest.keyPress(window.search_mode.view(), Qt.Key.Key_Return)
        QTest.keyRelease(window.search_mode, Qt.Key.Key_Return)
        self.assertEqual(window.search_mode.currentText(), "Advanced")
        self.assertFalse(window.search_mode.view().isVisible())

        window.search_mode.setFocus()
        QTest.keyClick(window.search_mode, Qt.Key.Key_Return)
        QTest.keyClick(window.search_mode.view(), Qt.Key.Key_Tab)
        self.assertFalse(window.search_mode.view().isVisible())
        self.assertIs(self.app.focusWidget(), window.search_input)

        replied = []
        window.reply_requested.connect(lambda: replied.append(True))
        window.reply_action.setEnabled(True)
        reply_button = window.message_action_buttons[0]
        reply_button.setFocus()
        QTest.keyClick(reply_button, Qt.Key.Key_Return)
        self.assertEqual(replied, [True])
        window.reply_action.setEnabled(False)
        QTest.keyClick(reply_button, Qt.Key.Key_Return)
        self.assertEqual(replied, [True])

    def test_arrows_select_rows_and_enter_activates_selected_item(self):
        dialog = TemplateManagerDialog(None)
        dialog.show_templates((MailTemplate("one", "First", "", ""),
                               MailTemplate("two", "Second", "", "")))
        self.show(dialog)
        edited = []
        dialog.edit_button.clicked.connect(lambda: edited.append(dialog.selected_id()))
        dialog.templates.setFocus()
        QTest.keyClick(dialog.templates, Qt.Key.Key_Down)
        QTest.keyClick(dialog.templates, Qt.Key.Key_Return)
        self.assertEqual(edited, ["two"])

        window = MailboxWindow(demo=False)
        date = datetime(2026, 1, 1, tzinfo=timezone.utc)
        draft = MessageSummary("draft", "", (), "Draft", date, True, is_draft=True)
        window.show_messages((draft,), folder_selected=True)
        window.show_folders(
            (Folder("inbox", "Inbox"), Folder("drafts", "Drafts")),
            gmail_folders=(Folder("gmail:Work", "Work"),),
        )
        self.show(window)
        switched = []
        window.folder_selected.connect(switched.append)
        window.select_folder("drafts")
        window.folders.setFocus()
        QTest.keyClick(window.folders, Qt.Key.Key_Down)
        self.assertEqual(switched, ["drafts", "gmail:Work"])
        opened = []
        window.edit_draft_requested.connect(lambda: opened.append(True))
        window.messages.setFocus()
        window.messages.setCurrentItem(window.messages.topLevelItem(0))
        QTest.keyClick(window.messages, Qt.Key.Key_Return)
        self.assertEqual(opened, [True])

    def test_tab_exits_composer_template_popup_in_both_directions(self):
        window = ComposerWindow(None, demo=False)
        window.show_templates((MailTemplate("one", "First", "", ""),
                               MailTemplate("two", "Second", "", "")))
        self.show(window)
        window.templates.setFocus()
        QTest.keyClick(window.templates, Qt.Key.Key_Return)
        QTest.keyClick(window.templates.view(), Qt.Key.Key_Down)
        QTest.keyClick(window.templates.view(), Qt.Key.Key_Tab)
        self.assertFalse(window.templates.view().isVisible())
        self.assertEqual(window.templates.currentText(), "Second")
        self.assertIs(self.app.focusWidget(), window.apply_button)
        window.templates.setFocus()
        QTest.keyClick(window.templates, Qt.Key.Key_Return)
        QTest.keyClick(window.templates.view(), Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        self.assertFalse(window.templates.view().isVisible())
        self.assertIs(self.app.focusWidget(), window.body_field)

    def test_enter_opens_only_draft_while_local_read_is_pending(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        draft = Draft("only-draft", "", subject="A draft", body="Saved body")
        with closing(InboxService(directory / "mail.sqlite3")) as service:
            service.save_draft(draft).result(5)
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            controller._snapshot = service.snapshot().result(5)
            controller._folder_id = "drafts"
            controller._render_folders()
            self.show(window)
            pending = Future()
            with patch.object(service, "read_draft", return_value=pending):
                window.folders.setFocus()
                self.assertEqual(window.messages.selectedItems(), [])
                QTest.keyClick(window.folders, Qt.Key.Key_Tab)
                self.assertIs(self.app.focusWidget(), window.messages)
                self.assertEqual(len(window.messages.selectedItems()), 1)
                QTest.keyClick(window.messages, Qt.Key.Key_Return)
                self.assertEqual(controller._editors, {})
                pending.set_result(draft)
                self.app.processEvents()
                editor = controller._editors[draft.id]
                self.assertEqual(editor.window.body_field.toPlainText(), "Saved body")
                editor.window.close()
            window.close()
