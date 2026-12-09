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
    GmailReadState,
    MailTemplate,
    MessageSummary,
    MissingContent,
    Submission,
)
from .validation import recipient_keys


OVERSIZED_BODY = "Body exceeds the 2 MiB download limit."
PENDING_BODY = "Message body is waiting to download."


@dataclass(frozen=True)
class CachedMessage:
    summary: MessageSummary
    body: str | None
    missing_reason: str = ""
    local_sent: bool = False


@dataclass(frozen=True)
class InboxSnapshot:
    account: str
    messages: tuple[MessageSummary, ...]
    drafts: tuple[MessageSummary, ...] = ()
    sent: tuple[MessageSummary, ...] = ()
    folders: tuple[Folder, ...] = ()
    folder_messages: dict[str, tuple[MessageSummary, ...]] = field(default_factory=dict)
    trashed_inbox_ids: frozenset[str] = frozenset()
    spam_ids: frozenset[str] = frozenset()
    classified_ids: frozenset[str] = frozenset()
    spam_sources: dict[str, str] = field(default_factory=dict)

    def incoming_messages(self, *, online: bool) -> tuple[MessageSummary, ...]:
        # Keep the current remote copy's ID so mailbox actions use its real UID.
        current_label_ids = {
            mail.gmail_message_id
            for folder in self.folders
            if folder.role == "mail" and folder.provider_present
            for mail in self.folder_messages.get(folder.id, ())
            if mail.provider_present and mail.gmail_message_id is not None
        }
        incoming = {}
        for mail in self.messages:
            if not mail.provider_present and (
                online
                or mail.id in self.trashed_inbox_ids
                or mail.gmail_message_id in current_label_ids
            ):
                continue
            key = mail.gmail_message_id or mail.id
            if key not in incoming or mail.provider_present:
                incoming[key] = mail
        for folder in self.folders:
            if folder.role != "junk":
                continue
            for mail in self.folder_messages.get(folder.id, ()):
                if not mail.provider_present:
                    continue
                key = mail.gmail_message_id or mail.id
                if key not in incoming or not incoming[key].provider_present:
                    incoming[key] = mail
        return tuple(
            sorted(
                incoming.values(), key=lambda mail: (mail.date, mail.id), reverse=True
            )
        )


    def sent_messages(self, *, online: bool) -> tuple[MessageSummary, ...]:
        sent = {}
        for folder in self.folders:
            if folder.role != "sent":
                continue
            for mail in self.folder_messages.get(folder.id, ()):
                if online and not mail.provider_present:
                    continue
                key = mail.gmail_message_id or mail.id
                if key not in sent or mail.provider_present:
                    sent[key] = mail
        header_keys: dict[str, set[str]] = {}
        for key, mail in sent.items():
            if mail.internet_message_id:
                header_keys.setdefault(mail.internet_message_id, set()).add(key)
        # If a refresh was incomplete, hide the duplicate while keeping the
        # local record's confirmation status unchanged.
        for mail in self.sent:
            key = mail.gmail_message_id or mail.id
            if not mail.gmail_message_id and mail.internet_message_id:
                matches = header_keys.get(mail.internet_message_id, set())
                if len(matches) == 1:
                    key = next(iter(matches))
            sent[key] = mail
        return tuple(sorted(sent.values(), key=lambda mail: (mail.date, mail.id), reverse=True))


def remote_folder_id(message_id: str) -> str:
    parts = message_id.rsplit(":", 2)
    return parts[0] if len(parts) == 3 else "inbox"


class DraftConflict(Exception):
    """The draft has changed or its submission prevents another write."""


class SubmissionBlocked(DraftConflict):
    """The draft already has a submission that cannot be retried."""


class TemplateConflict(Exception):
    """The requested name is taken or the selected template no longer exists."""


class InboxCache:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        if read_only:
            self._db = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1
            )
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=3)
        try:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS profile (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    account TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spam_labels (
                    identity TEXT PRIMARY KEY, spam INTEGER NOT NULL, source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sender_whitelist (
                    address TEXT PRIMARY KEY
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
                CREATE TABLE IF NOT EXISTS inbox_trash_moves (
                    uid_validity INTEGER NOT NULL,
                    uid INTEGER NOT NULL,
                    PRIMARY KEY (uid_validity, uid)
                );
                CREATE TABLE IF NOT EXISTS gmail_folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    present INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'mail'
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
                CREATE TABLE IF NOT EXISTS templates (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL UNIQUE,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    recipients_json TEXT NOT NULL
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
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                columns = self._db.execute("PRAGMA table_info(gmail_folders)")
                if "role" not in {column[1] for column in columns}:
                    self._db.execute(
                        "ALTER TABLE gmail_folders ADD COLUMN role TEXT NOT NULL DEFAULT 'mail'"
                    )
                columns = {
                    row[1] for row in self._db.execute("PRAGMA table_info(submissions)")
                }
                for column in ("message_id", "provider_message_id"):
                    if column not in columns:
                        self._db.execute(
                            f"ALTER TABLE submissions ADD COLUMN {column} TEXT"
                        )
        except sqlite3.Error:
            self._db.close()
            raise

    @property
    def account(self) -> str:
        row = self._db.execute("SELECT account FROM profile WHERE id = 1").fetchone()
        return row[0] if row else ""

    def remove_account(self, account: str) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if not account or self.account != account:
                raise ValueError("The local account has changed.")
            self._db.execute("DELETE FROM submissions")
            self._db.execute("DELETE FROM drafts")
            self._db.execute("DELETE FROM templates")
            self._db.execute("DELETE FROM sender_whitelist")
            self._db.execute("DELETE FROM spam_labels")
            self._db.execute("DELETE FROM inbox_trash_moves")
            self._db.execute("DELETE FROM folder_messages")
            self._db.execute("DELETE FROM gmail_folders")
            self._db.execute("DELETE FROM inbox")
            self._db.execute("DELETE FROM scan_uids")
            self._db.execute("DELETE FROM profile WHERE account = ?", (account,))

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
                INSERT INTO gmail_folders (id, name, present, role) VALUES (?, ?, 1, ?)
                ON CONFLICT (id) DO UPDATE SET
                    name = excluded.name, present = 1, role = excluded.role
                """,
                [(folder.id, folder.name, folder.role) for folder in folders],
            )

    def save_read_states(
        self, folder_id: str, uid_validity: int, states: dict[int, GmailReadState]
    ) -> None:
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = " AND folder_id = ?" if scope else ""
        with self._db:
            self._db.executemany(
                f"""
                UPDATE {table}
                SET headers = json_set(headers, '$.is_read', json(?), '$.gmail_message_id', ?)
                WHERE uid_validity = ? AND uid = ?{folder_filter}
                """,
                [
                    (
                        json.dumps(state.is_read),
                        state.gmail_message_id,
                        uid_validity,
                        uid,
                        *scope,
                    )
                    for uid, state in states.items()
                ],
            )
            # A Gmail message can be cached under multiple labels with different UIDs.
            for cached_table in ("inbox", "folder_messages"):
                self._db.executemany(
                    f"""
                    UPDATE {cached_table}
                    SET headers = json_set(headers, '$.is_read', json(?))
                    WHERE json_extract(headers, '$.gmail_message_id') = ?
                    """,
                    [
                        (json.dumps(state.is_read), state.gmail_message_id)
                        for state in states.values()
                    ],
                )

    def trash_folder(self) -> Folder | None:
        rows = self._db.execute(
            "SELECT id, name FROM gmail_folders WHERE role = 'trash' AND present = 1"
        ).fetchall()
        return Folder(*rows[0], role="trash") if len(rows) == 1 else None

    def reusable_uids(self, folder_id: str, uid_validity: int) -> dict[int, str]:
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = " AND folder_id = ?" if scope else ""
        rows = self._db.execute(
            f"""
            SELECT uid, json_extract(headers, '$.gmail_message_id') FROM {table}
            WHERE uid_validity = ?{folder_filter}
                AND (body IS NOT NULL OR missing_reason = ?)
            """,
            (uid_validity, *scope, OVERSIZED_BODY),
        )
        return {uid: identity for uid, identity in rows if identity}

    def record_reused_messages(
        self, folder_id: str, uid_validity: int, states: dict[int, GmailReadState]
    ) -> None:
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = " AND folder_id = ?" if scope else ""
        with self._db:
            self._db.executemany(
                f"""
                UPDATE {table}
                SET headers = json_set(headers, '$.is_read', json(?)), present = 1
                WHERE uid_validity = ? AND uid = ?{folder_filter}
                    AND (present = 0 OR json_extract(headers, '$.is_read') IS NOT ?)
                """,
                (
                    (json.dumps(state.is_read), uid_validity, uid, *scope, state.is_read)
                    for uid, state in states.items()
                ),
            )
            self._db.executemany(
                "INSERT INTO scan_uids VALUES (?)", ((uid,) for uid in states)
            )

    def record_listed_messages(
        self, folder_id: str, uid_validity: int, uids: tuple[int, ...]
    ) -> None:
        # A fresh UID list confirms membership for the same mailbox epoch.
        # Keep the committed read flags when only membership needs rechecking.
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = " AND folder_id = ?" if scope else ""
        with self._db:
            self._db.executemany(
                f"""
                UPDATE {table} SET present = 1
                WHERE present = 0 AND uid_validity = ? AND uid = ?{folder_filter}
                """,
                ((uid_validity, uid, *scope) for uid in uids),
            )
            self._db.executemany("INSERT INTO scan_uids VALUES (?)", ((uid,) for uid in uids))

    def commit_batch(
        self,
        uid_validity: int,
        batch: list[tuple[int, CachedMessage]],
        folder_id: str = "inbox",
        *,
        preview: bool = False,
        track_scan: bool = True,
    ) -> None:
        with self._db:
            self._write_batch(uid_validity, batch, folder_id, preview=preview)
            if not preview and track_scan:
                self._db.executemany(
                    "INSERT INTO scan_uids VALUES (?)", ((uid,) for uid, _ in batch)
                )

    def _write_batch(
        self,
        uid_validity: int,
        batch: list[tuple[int, CachedMessage]],
        folder_id: str,
        *,
        preview: bool = False,
    ) -> None:
        table, columns, placeholders, scope = self._mailbox_scope(folder_id)
        update = "DO NOTHING" if preview else f"""
            DO UPDATE SET headers = excluded.headers,
                body = COALESCE(excluded.body, {table}.body),
                missing_reason = excluded.missing_reason, present = 1
        """
        for uid, message in batch:
            headers = asdict(message.summary)
            headers["date"] = message.summary.date.isoformat()
            self._db.execute(
                f"""
                INSERT INTO {table} (
                    {columns}uid_validity, uid, headers, body, missing_reason, present
                ) VALUES ({placeholders}?, ?, ?, ?, ?, 1)
                ON CONFLICT ({columns}uid_validity, uid) {update}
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

    def finish_scan(
        self,
        uid_validity: int,
        folder_id: str = "inbox",
        *,
        observed_uids: tuple[int, ...] | None = None,
    ) -> None:
        table, _, _, scope = self._mailbox_scope(folder_id)
        folder_filter = "folder_id = ? AND " if scope else ""
        with self._db:
            if observed_uids is not None:
                # Sent downloads a recent window. Older listed UIDs are still present.
                self._db.executemany(
                    "INSERT OR IGNORE INTO scan_uids VALUES (?)",
                    ((uid,) for uid in observed_uids),
                )
            self._db.execute(
                f"""
                UPDATE {table} SET present = 0
                WHERE {folder_filter}present = 1 AND (
                    uid_validity != ? OR uid NOT IN (SELECT uid FROM scan_uids)
                )
                """,
                (*scope, uid_validity),
            )
            if folder_id == "inbox":
                # A complete scan can find a message that Gmail restored to Inbox.
                self._db.execute(
                    """
                    DELETE FROM inbox_trash_moves
                    WHERE uid_validity = ? AND uid IN (SELECT uid FROM scan_uids)
                    """,
                    (uid_validity,),
                )
            elif observed_uids is not None:
                self._reconcile_cached_sent(folder_id)

    def _reconcile_cached_sent(self, folder_id: str) -> None:
        attempts = self.unreconciled_sent()
        if not attempts:
            return
        matches: dict[str, set[str | None]] = {}
        for header_id, gmail_id in self._db.execute("""
            SELECT json_extract(m.headers, '$.internet_message_id'),
                   json_extract(m.headers, '$.gmail_message_id')
            FROM folder_messages AS m JOIN gmail_folders AS f ON f.id = m.folder_id
            WHERE m.folder_id = ? AND m.present = 1 AND f.role = 'sent' AND f.present = 1
            """, (folder_id,)):
            if header_id:
                matches.setdefault(header_id, set()).add(gmail_id)
        for attempt_id, header_id in attempts:
            ids = matches.get(header_id, set())
            if len(ids) == 1:
                gmail_id = next(iter(ids))
                if gmail_id:
                    self._confirm_sent(attempt_id, gmail_id)

    def save_move_memberships(
        self,
        source: Folder,
        source_epoch: int,
        destination: Folder,
        destination_epoch: int,
        copies: dict[int, tuple[int, GmailReadState]],
        moved_uids: tuple[int, ...],
    ) -> None:
        table, _, _, scope = self._mailbox_scope(source.id)
        folder_filter = " AND folder_id = ?" if scope else ""
        with self._db:
            batch = []
            for source_uid, (destination_uid, state) in copies.items():
                row = self._db.execute(
                    f"""
                    SELECT headers, body, missing_reason FROM {table}
                    WHERE uid_validity = ? AND uid = ?{folder_filter}
                    """,
                    (source_epoch, source_uid, *scope),
                ).fetchone()
                if row is None:
                    raise ValueError("Moved message is missing from the local cache.")
                headers, body, reason = row
                summary = self._summary(headers, 1)
                if summary.gmail_message_id not in (None, state.gmail_message_id):
                    raise ValueError("Moved message identity differs from the cache.")
                destination_id = f"{destination_epoch}:{destination_uid}"
                if destination.id != "inbox":
                    destination_id = f"{destination.id}:{destination_id}"
                copied = replace(
                    summary, id=destination_id, is_read=state.is_read,
                    gmail_message_id=state.gmail_message_id,
                )
                batch.append((destination_uid, CachedMessage(copied, body, reason)))
            self._write_batch(destination_epoch, batch, destination.id)
            self._db.executemany(
                f"""
                UPDATE {table}
                SET present = 0, headers = json_set(headers, '$.gmail_message_id', ?)
                WHERE uid_validity = ? AND uid = ?{folder_filter}
                """,
                (
                    (copies[uid][1].gmail_message_id, source_epoch, uid, *scope)
                    for uid in moved_uids
                ),
            )
            if source.id == "inbox" and destination.role == "trash":
                self._db.executemany(
                    "INSERT OR IGNORE INTO inbox_trash_moves VALUES (?, ?)",
                    ((source_epoch, uid) for uid in moved_uids),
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
                   COALESCE(s.updated_at, d.updated_at), s.state,
                   s.provider_message_id, s.message_id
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
            provider_message_id,
            header_id,
        ) in draft_rows:
            summary = self._draft_summary(
                draft_id, sender, recipient, cc, bcc, subject, updated_at, state
            )
            if state == "accepted":
                sent.append(replace(
                    summary, gmail_message_id=provider_message_id, internet_message_id=header_id
                ))
            else:
                drafts.append(summary)
        folders = tuple(
            Folder(folder_id, name, role=role, provider_present=bool(present))
            for folder_id, name, present, role in self._db.execute(
                "SELECT id, name, present, role FROM gmail_folders ORDER BY name COLLATE NOCASE"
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
        confirmed_moves = {
            f"{epoch}:{uid}"
            for epoch, uid in self._db.execute(
                "SELECT uid_validity, uid FROM inbox_trash_moves"
            )
        }
        # Recognise moves cached before explicit move records were stored.
        gmail_ids_in_trash = {
            mail.gmail_message_id
            for folder in folders
            if folder.role == "trash" and folder.provider_present
            for mail in by_folder[folder.id]
            if mail.provider_present and mail.gmail_message_id is not None
        }
        trashed_inbox_ids = frozenset(
            mail.id
            for mail in messages
            if not mail.provider_present
            and (
                mail.id in confirmed_moves
                or mail.gmail_message_id in gmail_ids_in_trash
            )
        )
        labels = {
            identity: (spam, source)
            for identity, spam, source in self._db.execute(
                "SELECT identity, spam, source FROM spam_labels"
            )
        }
        copies = (*messages, *(mail for rows in by_folder.values() for mail in rows))
        # A stale label row stays readable in the cache. Hide it in the label
        # view when a current Gmail copy is known elsewhere.
        current_ids = {
            mail.gmail_message_id for mail in copies
            if mail.provider_present and mail.gmail_message_id is not None
        }
        for folder in folders:
            if folder.role == "mail":
                by_folder[folder.id] = [
                    mail for mail in by_folder[folder.id]
                    if mail.provider_present or mail.gmail_message_id not in current_ids
                ]
        spam_sources = {}
        classified_ids = set()
        for mail in copies:
            label = labels.get(mail.gmail_message_id or mail.id)
            if label is None:
                continue
            spam, source = label
            classified_ids.add(mail.id)
            if spam:
                spam_sources[mail.id] = source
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
            trashed_inbox_ids,
            frozenset(spam_sources),
            frozenset(classified_ids),
            spam_sources,
        )

    def whitelist(self) -> tuple[str, ...]:
        return tuple(
            row[0]
            for row in self._db.execute(
                "SELECT address FROM sender_whitelist ORDER BY address"
            )
        )

    def change_whitelist(self, address: str, add: bool) -> None:
        keys = recipient_keys(address)
        if len(keys) != 1:
            raise ValueError("Enter one complete email address.")
        with self._db:
            if add:
                self._db.execute(
                    "INSERT OR IGNORE INTO sender_whitelist VALUES (?)", keys
                )
                self._clear_model_spam_for_sender(keys[0])
            else:
                self._db.execute("DELETE FROM sender_whitelist WHERE address = ?", keys)

    def _clear_model_spam_for_sender(self, address: str) -> None:
        rows = self._db.execute("""
            WITH cached_headers AS (
                SELECT headers FROM inbox
                UNION ALL
                SELECT headers FROM folder_messages
            )
            SELECT label.identity, json_extract(mail.headers, '$.sender')
            FROM cached_headers AS mail
            JOIN spam_labels AS label ON label.identity = COALESCE(
                NULLIF(json_extract(mail.headers, '$.gmail_message_id'), ''),
                json_extract(mail.headers, '$.id')
            )
            WHERE label.spam = 1 AND label.source = 'model'
            """)
        matches = {
            (identity,)
            for identity, sender in rows
            if self._sender_key(sender or "") == address
        }
        self._db.executemany(
            """
            UPDATE spam_labels SET spam = 0, source = 'whitelist'
            WHERE identity = ? AND spam = 1 AND source = 'model'
            """,
            matches,
        )

    @staticmethod
    def _sender_key(sender: str) -> str:
        try:
            keys = recipient_keys(sender)
        except ValueError:
            return ""
        return keys[0] if len(keys) == 1 else ""

    def classify_candidates(self) -> list[tuple[str, str, str]]:
        whitelist = set(self.whitelist())
        seen = set()
        candidates = []
        rows = self._db.execute("""
            WITH incoming AS (
                SELECT headers, body FROM inbox WHERE present = 1
                UNION ALL
                SELECT m.headers, m.body FROM folder_messages AS m
                JOIN gmail_folders AS f ON f.id = m.folder_id
                WHERE m.present = 1 AND f.present = 1 AND f.role = 'junk'
            )
            SELECT headers, body FROM incoming
            WHERE NOT EXISTS (
                SELECT 1 FROM spam_labels AS label WHERE label.identity = COALESCE(
                    NULLIF(json_extract(incoming.headers, '$.gmail_message_id'), ''),
                    json_extract(incoming.headers, '$.id')
                )
            )
            """).fetchall()
        for headers, body in rows:
            mail = self._summary(headers, 1)
            key = mail.gmail_message_id or mail.id
            if key in seen:
                continue
            sender = self._sender_key(mail.sender)
            if sender in whitelist:
                self.store_classification(key, False, "whitelist")
            elif body and body.strip():
                candidates.append((key, body, sender))
            else:
                # Another mailbox copy may have the complete body.
                continue
            seen.add(key)
        return candidates

    def save_model_results(self, results: list[tuple[str, str, bool]]) -> None:
        whitelist = set(self.whitelist())
        with self._db:
            # A manual correction may have arrived while inference was running.
            self._db.executemany(
                "INSERT OR IGNORE INTO spam_labels VALUES (?, ?, ?)",
                [
                    (
                        (key, False, "whitelist")
                        if sender in whitelist
                        else (key, spam, "model")
                    )
                    for key, sender, spam in results
                ],
            )

    def store_classification(self, identity: str, spam: bool, source: str) -> None:
        with self._db:
            if source == "manual":
                self._db.execute(
                    "INSERT INTO spam_labels VALUES (?, ?, ?) ON CONFLICT(identity) DO UPDATE SET spam=excluded.spam, source=excluded.source",
                    (identity, spam, source),
                )
            else:
                self._db.execute(
                    "INSERT OR IGNORE INTO spam_labels VALUES (?, ?, ?)",
                    (identity, spam, source),
                )

    @staticmethod
    def _draft_summary(
        draft_id: str,
        sender: str,
        recipient: str,
        cc: str,
        bcc: str,
        subject: str,
        updated_at: str,
        state: str | None,
    ) -> MessageSummary:
        return MessageSummary(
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

    def search_records(self) -> tuple[CachedMessage, ...]:
        rows = self._db.execute("""
            SELECT headers, present, body FROM inbox
            UNION ALL
            SELECT m.headers, m.present AND f.present, m.body
            FROM folder_messages AS m JOIN gmail_folders AS f ON f.id = m.folder_id
            """)
        downloaded = tuple(
            CachedMessage(self._summary(headers, present), body)
            for headers, present, body in rows
        )
        sent = self._db.execute("""
            SELECT d.id, d.sender, d.recipient_to, d.cc, d.bcc, d.subject,
                   s.updated_at, s.state, s.provider_message_id, d.body
            FROM drafts AS d JOIN submissions AS s ON s.draft_id = d.id
            WHERE s.state = 'accepted'
            """)
        return downloaded + tuple(
            CachedMessage(
                replace(self._draft_summary(*headers), gmail_message_id=provider_id),
                body,
                local_sent=True,
            )
            for *headers, provider_id, body in sent
        )

    def list_templates(self) -> tuple[MailTemplate, ...]:
        rows = self._db.execute("""
            SELECT id, name, subject, body, recipients_json FROM templates ORDER BY name_key
            """)
        return tuple(
            MailTemplate(
                template_id, name, subject, body, tuple(json.loads(recipients))
            )
            for template_id, name, subject, body, recipients in rows
        )

    def save_template(self, template: MailTemplate, *, create: bool) -> None:
        fields = (
            template.name,
            template.name.casefold(),
            template.subject,
            template.body,
            json.dumps(template.recipients),
            template.id,
        )
        try:
            with self._db:
                if create:
                    self._db.execute(
                        """
                        INSERT INTO templates (name, name_key, subject, body, recipients_json, id)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        fields,
                    )
                else:
                    updated = self._db.execute(
                        """
                        UPDATE templates
                        SET name = ?, name_key = ?, subject = ?, body = ?, recipients_json = ?
                        WHERE id = ?
                        """,
                        fields,
                    )
                    if updated.rowcount != 1:
                        raise TemplateConflict("This template no longer exists.")
        except sqlite3.IntegrityError:
            raise TemplateConflict(
                "A template with this name already exists."
            ) from None

    def delete_template(self, template_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM templates WHERE id = ?", (template_id,))

    def save_draft(self, draft: Draft) -> DraftSaved:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            self._write_draft(draft)
        return DraftSaved(draft.id)

    def delete_draft(self, draft: Draft) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            if self.read_draft(draft.id) != draft:
                raise DraftConflict("The saved draft has changed or is already gone.")
            self._db.execute("DELETE FROM drafts WHERE id = ?", (draft.id,))
            self._db.execute(
                "DELETE FROM submissions WHERE draft_id = ? AND state = 'failed'",
                (draft.id,),
            )

    def save_for_send(self, draft: Draft, previous: Draft | None) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            if self.read_draft(draft.id) != previous:
                raise DraftConflict(
                    "Draft changed on disk. Reopen the saved draft before sending."
                )
            self._write_draft(draft)

    def begin_submission(self, attempt_id: str, draft: Draft, message_id: str) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_unlocked(draft.id)
            if self.read_draft(draft.id) != draft:
                raise DraftConflict(
                    "Draft changed before submission. Reopen it and review."
                )
            self._db.execute(
                """
                INSERT INTO submissions (id, draft_id, state, updated_at, message_id)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (
                    attempt_id,
                    draft.id,
                    datetime.now(timezone.utc).isoformat(),
                    message_id,
                ),
            )

    def unreconciled_sent(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._db.execute("""
            SELECT id, message_id FROM submissions
            WHERE state = 'accepted' AND message_id IS NOT NULL
                AND provider_message_id IS NULL
            ORDER BY updated_at
            """))

    def confirm_sent(self, attempt_id: str, provider_message_id: str) -> None:
        with self._db:
            self._confirm_sent(attempt_id, provider_message_id)

    def _confirm_sent(self, attempt_id: str, provider_message_id: str) -> None:
        self._db.execute(
            """
            UPDATE submissions SET provider_message_id = ?
            WHERE id = ? AND state = 'accepted' AND provider_message_id IS NULL
            """,
            (provider_message_id, attempt_id),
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
        summary = self._summary(headers, present)
        if body is None and summary.gmail_message_id is not None:
            # Gmail labels share a message body, while each folder keeps its own UID.
            cached = self._db.execute(
                """
                SELECT body FROM inbox
                WHERE body IS NOT NULL AND json_extract(headers, '$.gmail_message_id') = ?
                UNION ALL
                SELECT body FROM folder_messages
                WHERE body IS NOT NULL AND json_extract(headers, '$.gmail_message_id') = ?
                LIMIT 1
                """,
                (summary.gmail_message_id, summary.gmail_message_id),
            ).fetchone()
            if cached is not None:
                body = cached[0]
        if body is None:
            return MissingContent(reason)
        return AvailableContent(summary, body)

    @staticmethod
    def _summary(headers: str, present: int) -> MessageSummary:
        fields = json.loads(headers)
        fields["date"] = datetime.fromisoformat(fields["date"])
        for field in ("recipients", "cc", "bcc", "references"):
            fields[field] = tuple(fields[field])
        return replace(MessageSummary(**fields), provider_present=bool(present))

    def close(self) -> None:
        self._db.close()
