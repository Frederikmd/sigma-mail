"""Exercise local drafts across two app processes against a legacy Inbox cache."""

import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from sigma_mail.__main__ import main
from sigma_mail.composer import ComposerWindow
from sigma_mail.widgets import MailboxWindow


def seed_legacy_inbox(path: Path) -> None:
    headers = {
        "id": "42:7",
        "sender": "Sender <sender@example.org>",
        "recipients": ["owner@example.org"],
        "cc": [],
        "bcc": [],
        "subject": "Cached before drafts",
        "date": "2026-11-15T10:00:00+01:00",
        "is_read": False,
        "references": [],
    }
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE profile (id INTEGER PRIMARY KEY, account TEXT NOT NULL);
            CREATE TABLE inbox (
                uid_validity INTEGER NOT NULL, uid INTEGER NOT NULL,
                headers TEXT NOT NULL, body TEXT, missing_reason TEXT NOT NULL,
                present INTEGER NOT NULL, PRIMARY KEY (uid_validity, uid)
            );
            """)
        db.execute("INSERT INTO profile VALUES (?, ?)", (1, "owner@example.org"))
        db.execute(
            "INSERT INTO inbox VALUES (?, ?, ?, ?, ?, ?)",
            (42, 7, json.dumps(headers), "Previously downloaded body", "", 1),
        )


class LocalDraftTest(unittest.TestCase):
    def test_offline_save_restart_edit_and_failed_update(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "inbox.sqlite3"
            seed_legacy_inbox(path)
            for phase in ("create", "reopen"):
                env = os.environ.copy()
                env.setdefault("QT_QPA_PLATFORM", "offscreen")
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "checks.test_local_drafts",
                        phase,
                        str(path),
                    ],
                    env=env,
                    check=True,
                    timeout=20,
                )
                with closing(sqlite3.connect(path)) as db:
                    rows = db.execute("SELECT id, body FROM drafts").fetchall()
                self.assertEqual(len(rows), 1)
                if phase == "create":
                    first_id, body = rows[0]
                    self.assertEqual(body, "Original text")
                else:
                    self.assertEqual(rows, [(first_id, "Edited text")])


def exercise_app(phase: str, path: Path) -> int:
    def wait_for(condition) -> None:
        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() >= deadline:
                raise AssertionError("Timed out waiting for the draft UI")
            QTest.qWait(10)

    def visible_editor(window: MailboxWindow) -> ComposerWindow:
        return next(
            editor
            for editor in window.findChildren(ComposerWindow)
            if editor.isVisible()
        )

    def run(app: QApplication) -> int:
        window = next(w for w in app.topLevelWidgets() if isinstance(w, MailboxWindow))
        wait_for(window.new_action.isEnabled)
        assert "Offline cache" in window.demo_status.text()
        window.select_message("42:7")
        wait_for(lambda: window.body.toPlainText() == "Previously downloaded body")
        assert window.subject.text() == "Cached before drafts"

        if phase == "create":
            window.new_action.trigger()
            editor = visible_editor(window)
            editor.to_field.setText("unfinished@")
            editor.cc_field.setText("partial CC")
            editor.bcc_field.setText("partial BCC")
            editor.subject_field.setText("Local check")
            editor.body_field.setPlainText("Original text")
            editor.save_button.click()
            wait_for(lambda: editor.save_status.text() == "Draft saved on this device.")
            assert window.close()
            return 0

        window.select_folder("drafts")
        assert window.messages.topLevelItemCount() == 1
        window.messages.setCurrentItem(window.messages.topLevelItem(0))
        wait_for(window.edit_draft_action.isEnabled)
        window.edit_draft_action.trigger()
        editor = visible_editor(window)
        assert editor.to_field.text() == "unfinished@"
        assert editor.cc_field.text() == "partial CC"
        assert editor.bcc_field.text() == "partial BCC"
        assert editor.subject_field.text() == "Local check"
        assert editor.body_field.toPlainText() == "Original text"
        editor.body_field.setPlainText("Edited text")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TRIGGER fail_update BEFORE UPDATE ON drafts
                BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END
                """)
        with patch.object(
            editor, "ask_close_choice", return_value=QMessageBox.StandardButton.Save
        ):
            assert not window.close()
        wait_for(lambda: "Draft not saved" in editor.save_status.text())
        assert editor.isVisible() and window.isVisible()
        assert editor.body_field.toPlainText() == "Edited text"
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT body FROM drafts").fetchall() == [
                ("Original text",)
            ]
            db.execute("DROP TRIGGER fail_update")
        editor.save_button.click()
        wait_for(lambda: editor.save_status.text() == "Draft saved on this device.")
        assert window.messages.topLevelItemCount() == 1
        assert window.close()
        return 0

    with (
        patch.object(QApplication, "exec", run),
        patch("sigma_mail.gmail_imap.imaplib.IMAP4_SSL") as imap,
    ):
        result = main(["--cache", str(path)])
        imap.assert_not_called()
        return result


if __name__ == "__main__":
    raise SystemExit(exercise_app(sys.argv[1], Path(sys.argv[2])))
