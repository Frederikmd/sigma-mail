"""SQLite cache for one Gmail Inbox profile. Used only on the storage thread."""

import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .models import AvailableContent, ContentResult, MessageSummary, MissingContent


@dataclass(frozen=True)
class CachedMessage:
    summary: MessageSummary
    body: str | None
    missing_reason: str = ""


@dataclass(frozen=True)
class InboxSnapshot:
    account: str
    messages: tuple[MessageSummary, ...]


class InboxCache:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=3)
        try:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS profile (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    account TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    uid_validity INTEGER NOT NULL,
                    uid INTEGER NOT NULL,
                    headers TEXT NOT NULL,
                    body TEXT,
                    missing_reason TEXT NOT NULL,
                    present INTEGER NOT NULL,
                    PRIMARY KEY (uid_validity, uid)
                );
                CREATE TEMP TABLE IF NOT EXISTS scan_uids (
                    uid INTEGER PRIMARY KEY
                );
                """)
        except sqlite3.Error:
            self._db.close()
            raise

    @property
    def account(self) -> str:
        row = self._db.execute("SELECT account FROM profile WHERE id = 1").fetchone()
        return row[0] if row else ""

    def begin_scan(self, account: str) -> None:
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO profile VALUES (1, ?)", (account,))
            if self.account != account:
                raise ValueError("This cache belongs to a different Gmail account.")
            self._db.execute("DELETE FROM scan_uids")

    def commit_batch(
        self, uid_validity: int, batch: list[tuple[int, CachedMessage]]
    ) -> None:
        with self._db:
            for uid, message in batch:
                headers = asdict(message.summary)
                headers["date"] = message.summary.date.isoformat()
                self._db.execute(
                    """
                    INSERT INTO inbox VALUES (?, ?, ?, ?, ?, 1)
                    ON CONFLICT (uid_validity, uid) DO UPDATE SET
                        headers = excluded.headers,
                        body = COALESCE(excluded.body, inbox.body),
                        missing_reason = excluded.missing_reason,
                        present = 1
                    """,
                    (
                        uid_validity,
                        uid,
                        json.dumps(headers),
                        message.body,
                        message.missing_reason,
                    ),
                )
                self._db.execute("INSERT INTO scan_uids VALUES (?)", (uid,))

    def finish_scan(self, uid_validity: int) -> None:
        with self._db:
            self._db.execute(
                """
                UPDATE inbox SET present = 0
                WHERE present = 1 AND (
                    uid_validity != ? OR uid NOT IN (SELECT uid FROM scan_uids)
                )
                """,
                (uid_validity,),
            )

    def snapshot(self) -> InboxSnapshot:
        rows = self._db.execute("SELECT headers, present FROM inbox").fetchall()
        messages = [self._summary(headers, present) for headers, present in rows]
        messages.sort(key=lambda message: (message.date, message.id), reverse=True)
        return InboxSnapshot(self.account, tuple(messages))

    def read_body(self, message_id: str) -> ContentResult:
        uid_validity, uid = map(int, message_id.split(":"))
        row = self._db.execute(
            """
            SELECT headers, present, body, missing_reason FROM inbox
            WHERE uid_validity = ? AND uid = ?
            """,
            (uid_validity, uid),
        ).fetchone()
        if row is None:
            return MissingContent("The message is missing from the local cache.")
        headers, present, body, reason = row
        if body is None:
            return MissingContent(reason)
        return AvailableContent(self._summary(headers, present), body)

    @staticmethod
    def _summary(headers: str, present: int) -> MessageSummary:
        fields = json.loads(headers)
        fields["date"] = datetime.fromisoformat(fields["date"])
        for field in ("recipients", "cc", "bcc", "references"):
            fields[field] = tuple(fields[field])
        return replace(MessageSummary(**fields), provider_present=bool(present))

    def close(self) -> None:
        self._db.close()
