"""SQLite cache for one Gmail Inbox profile. Used only on the storage thread."""

import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .models import (
    AvailableContent,
    ContentResult,
    Draft,
    DraftSaved,
    MessageSummary,
    MissingContent,
)


@dataclass(frozen=True)
class CachedMessage:
    summary: MessageSummary
    body: str | None
    missing_reason: str = ""


@dataclass(frozen=True)
class InboxSnapshot:
    account: str
    messages: tuple[MessageSummary, ...]
    drafts: tuple[MessageSummary, ...] = ()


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
                CREATE TABLE IF NOT EXISTS drafts (
                    id TEXT PRIMARY KEY,
                    sender TEXT NOT NULL,
                    recipient_to TEXT NOT NULL,
                    cc TEXT NOT NULL,
                    bcc TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    references_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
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
        draft_rows = self._db.execute("""
            SELECT id, sender, recipient_to, cc, bcc, subject, updated_at
            FROM drafts ORDER BY updated_at DESC, id
            """).fetchall()
        drafts = tuple(
            MessageSummary(
                id=draft_id,
                sender=sender,
                recipients=(recipient,) if recipient else (),
                cc=(cc,) if cc else (),
                bcc=(bcc,) if bcc else (),
                subject=subject,
                date=datetime.fromisoformat(updated_at),
                is_read=True,
                is_draft=True,
            )
            for draft_id, sender, recipient, cc, bcc, subject, updated_at in draft_rows
        )
        return InboxSnapshot(self.account, tuple(messages), drafts)

    def save_draft(self, draft: Draft) -> DraftSaved:
        with self._db:
            self._db.execute(
                """
                INSERT INTO drafts (
                    id, sender, recipient_to, cc, bcc, subject, body,
                    references_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    sender = excluded.sender,
                    recipient_to = excluded.recipient_to,
                    cc = excluded.cc,
                    bcc = excluded.bcc,
                    subject = excluded.subject,
                    body = excluded.body,
                    references_json = excluded.references_json,
                    updated_at = excluded.updated_at
                """,
                (
                    draft.id,
                    draft.sender,
                    draft.to,
                    draft.cc,
                    draft.bcc,
                    draft.subject,
                    draft.body,
                    json.dumps(draft.references),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return DraftSaved(draft.id)

    def read_draft(self, draft_id: str) -> Draft | None:
        row = self._db.execute(
            """
            SELECT id, sender, recipient_to, cc, bcc, subject, body, references_json
            FROM drafts WHERE id = ?
            """,
            (draft_id,),
        ).fetchone()
        if row is None:
            return None
        draft_id, sender, recipient, cc, bcc, subject, body, references = row
        return Draft(
            id=draft_id,
            sender=sender,
            to=recipient,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            references=tuple(json.loads(references)),
        )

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
