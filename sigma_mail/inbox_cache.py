"""SQLite cache for one Gmail profile. Used only on the storage thread."""

import json
import sqlite3
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .models import (
    AvailableContent,
    ContentResult,
    Draft,
    DraftSaved,
    Folder,
    MessageSummary,
    MissingContent,
    Submission,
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
    sent: tuple[MessageSummary, ...] = ()
    folders: tuple[Folder, ...] = ()
    folder_messages: dict[str, tuple[MessageSummary, ...]] = field(default_factory=dict)


class DraftConflict(Exception):
    """The draft has changed or its submission prevents another write."""


class SubmissionBlocked(DraftConflict):
    """The draft already has a submission that cannot be retried."""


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
                CREATE TABLE IF NOT EXISTS gmail_folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    present INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS folder_messages (
                    folder_id TEXT NOT NULL,
                    uid_validity INTEGER NOT NULL,
                    uid INTEGER NOT NULL,
                    headers TEXT NOT NULL,
                    body TEXT,
                    missing_reason TEXT NOT NULL,
                    present INTEGER NOT NULL,
                    PRIMARY KEY (folder_id, uid_validity, uid)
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
                CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('pending', 'accepted', 'failed', 'uncertain')
                    ),
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_submission
                ON submissions (draft_id) WHERE state != 'failed';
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

    def save_folders(self, folders: tuple[Folder, ...]) -> None:
        with self._db:
            self._db.execute("UPDATE gmail_folders SET present = 0")
            self._db.executemany(
                """
                INSERT INTO gmail_folders (id, name, present) VALUES (?, ?, 1)
                ON CONFLICT (id) DO UPDATE SET name = excluded.name, present = 1
                """,
                [(folder.id, folder.name) for folder in folders],
            )

    def commit_batch(
        self,
        uid_validity: int,
        batch: list[tuple[int, CachedMessage]],
        folder_id: str = "inbox",
    ) -> None:
        table, columns, placeholders, scope = self._mailbox_scope(folder_id)
        with self._db:
            for uid, message in batch:
                headers = asdict(message.summary)
                headers["date"] = message.summary.date.isoformat()
                self._db.execute(
                    f"""
                    INSERT INTO {table} (
                        {columns}uid_validity, uid, headers, body, missing_reason, present
                    ) VALUES ({placeholders}?, ?, ?, ?, ?, 1)
                    ON CONFLICT ({columns}uid_validity, uid) DO UPDATE SET
                        headers = excluded.headers,
                        body = COALESCE(excluded.body, {table}.body),
                        missing_reason = excluded.missing_reason,
                        present = 1
                    """,
                    (
                        *scope,
                        uid_validity,
                        uid,
                        json.dumps(headers),
                        message.body,
                        message.missing_reason,
                    ),
                )
                self._db.execute("INSERT INTO scan_uids VALUES (?)", (uid,))

    def finish_scan(self, uid_validity: int, folder_id: str = "inbox") -> None:
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = "folder_id = ? AND " if scope else ""
        with self._db:
            self._db.execute(
                f"""
                UPDATE {table} SET present = 0
                WHERE {folder_filter}present = 1 AND (
                    uid_validity != ? OR uid NOT IN (SELECT uid FROM scan_uids)
                )
                """,
                (*scope, uid_validity),
            )

    @staticmethod
    def _mailbox_scope(folder_id: str) -> tuple[str, str, str, tuple[str, ...]]:
        # The legacy Inbox table keeps its original IDs and schema.
        if folder_id == "inbox":
            return "inbox", "", "", ()
        return "folder_messages", "folder_id, ", "?, ", (folder_id,)

    def snapshot(self) -> InboxSnapshot:
        rows = self._db.execute("SELECT headers, present FROM inbox").fetchall()
        messages = [self._summary(headers, present) for headers, present in rows]
        messages.sort(key=lambda message: (message.date, message.id), reverse=True)
        draft_rows = self._db.execute("""
            SELECT d.id, d.sender, d.recipient_to, d.cc, d.bcc, d.subject,
                   COALESCE(s.updated_at, d.updated_at), s.state
            FROM drafts AS d
            LEFT JOIN submissions AS s ON s.draft_id = d.id AND s.state != 'failed'
            ORDER BY COALESCE(s.updated_at, d.updated_at) DESC, d.id
            """).fetchall()
        drafts = []
        sent = []
        for (
            draft_id,
            sender,
            recipient,
            cc,
            bcc,
            subject,
            updated_at,
            state,
        ) in draft_rows:
            summary = MessageSummary(
                id=draft_id,
                sender=sender,
                recipients=(recipient,) if recipient else (),
                cc=(cc,) if cc else (),
                bcc=(bcc,) if bcc else (),
                subject=subject,
                date=datetime.fromisoformat(updated_at),
                is_read=True,
                is_draft=state != "accepted",
                submission_locked=state in ("pending", "uncertain"),
            )
            if state == "accepted":
                sent.append(summary)
            else:
                drafts.append(summary)
        folders = tuple(
            Folder(folder_id, name, provider_present=bool(present))
            for folder_id, name, present in self._db.execute(
                "SELECT id, name, present FROM gmail_folders ORDER BY name COLLATE NOCASE"
            )
        )
        by_folder: dict[str, list[MessageSummary]] = {
            folder.id: [] for folder in folders
        }
        for folder_id, headers, present in self._db.execute("""
            SELECT m.folder_id, m.headers, m.present AND f.present
            FROM folder_messages AS m JOIN gmail_folders AS f ON f.id = m.folder_id
            """):
            by_folder[folder_id].append(self._summary(headers, present))
        return InboxSnapshot(
            self.account,
            tuple(messages),
            tuple(drafts),
            tuple(sent),
            folders,
            {
                folder_id: tuple(
                    sorted(rows, key=lambda mail: (mail.date, mail.id), reverse=True)
                )
                for folder_id, rows in by_folder.items()
            },
        )

    def save_draft(self, draft: Draft) -> DraftSaved:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            self._write_draft(draft)
        return DraftSaved(draft.id)

    def save_for_send(self, draft: Draft, previous: Draft | None) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            if self.read_draft(draft.id) != previous:
                raise DraftConflict(
                    "Draft changed on disk. Reopen the saved draft before sending."
                )
            self._write_draft(draft)

    def begin_submission(self, attempt_id: str, draft: Draft) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            if self.read_draft(draft.id) != draft:
                raise DraftConflict(
                    "Draft changed before submission. Reopen it and review."
                )
            self._db.execute(
                "INSERT INTO submissions VALUES (?, ?, 'pending', ?)",
                (attempt_id, draft.id, datetime.now(timezone.utc).isoformat()),
            )

    def record_submission(self, attempt_id: str, result: Submission) -> None:
        with self._db:
            updated = self._db.execute(
                """
                UPDATE submissions SET state = ?, updated_at = ?
                WHERE id = ? AND state = 'pending'
                """,
                (result.state, datetime.now(timezone.utc).isoformat(), attempt_id),
            )
            if updated.rowcount != 1:
                raise sqlite3.IntegrityError("Pending submission is missing.")

    def _require_unlocked(self, draft_id: str) -> None:
        state = self._db.execute(
            "SELECT state FROM submissions WHERE draft_id = ? AND state != 'failed'",
            (draft_id,),
        ).fetchone()
        if state is None:
            return
        if state[0] == "accepted":
            raise SubmissionBlocked(
                "Gmail already accepted this submission. Check Sent."
            )
        raise SubmissionBlocked(
            "Submission outcome unknown. Check Gmail Sent before sending again."
        )

    def _write_draft(self, draft: Draft) -> None:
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
        parts = message_id.rsplit(":", 2)
        folder_id = parts[0] if len(parts) == 3 else "inbox"
        uid_validity, uid = map(int, parts[-2:])
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = "folder_id = ? AND " if scope else ""
        folder_present = (
            " AND (SELECT present FROM gmail_folders WHERE id = folder_id)"
            if scope
            else ""
        )
        row = self._db.execute(
            f"""
            SELECT headers, present{folder_present}, body, missing_reason FROM {table}
            WHERE {folder_filter}uid_validity = ? AND uid = ?
            """,
            (*scope, uid_validity, uid),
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
