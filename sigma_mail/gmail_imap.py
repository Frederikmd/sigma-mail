"""Gmail mailbox access and plain-text message decoding."""

import base64
import imaplib
import re
import ssl
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from threading import Event
from typing import Literal

from .inbox_cache import CachedMessage
from .mail_body import extract_body
from .models import Folder, GmailReadState, MessageSummary

HOST = "imap.gmail.com"
PORT = 993
TIMEOUT = 10
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
BATCH_SIZE = 16
CREDENTIAL_SERVICE = "Sigma Mail Gmail IMAP"
LABEL_PREFIX = "gmail:"
SYSTEM_FOLDER_FLAGS = {
    rb"\all",
    rb"\archive",
    rb"\drafts",
    rb"\flagged",
    rb"\important",
    rb"\junk",
    rb"\noselect",
    rb"\sent",
    rb"\spam",
    rb"\starred",
    rb"\trash",
}
MoveState = Literal[
    "moved", "still in source", "in both folders", "missing from both folders"
]


class RefreshError(Exception):
    """An IMAP error safe to present without server replies or credentials."""


class AppPasswordRequired(RefreshError):
    """Gmail access needs a new or explicitly entered app password."""


class MailboxOutcomeUnknown(RefreshError):
    """A write was attempted and its full effect could not be confirmed."""


class MailboxRejected(RefreshError):
    """The Gmail session worked and can confirm the requested change did not occur."""


def _encode_label(name: str) -> str:
    def encode(match: re.Match[str]) -> str:
        value = match[0].encode("utf-16-be")
        encoded = base64.b64encode(value).decode("ascii").rstrip("=").replace("/", ",")
        return f"&{encoded}-"

    return re.sub(r"[^\x20-\x7e]+", encode, name.replace("&", "&-"))


def _decode_label(name: str) -> str:
    def decode(match: re.Match[str]) -> str:
        value = match[1].replace(",", "/")
        if not value:
            return "&"
        return base64.b64decode(value + "=" * (-len(value) % 4), validate=True).decode(
            "utf-16-be"
        )

    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, name)


def _quoted(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mailbox(folder_id: str) -> str:
    if folder_id == "inbox":
        return "INBOX"
    if not folder_id.startswith(LABEL_PREFIX):
        raise RefreshError("Choose a Gmail folder.")
    return _quoted(folder_id.removeprefix(LABEL_PREFIX))


@dataclass(frozen=True)
class Access:
    account: str
    password: str = field(default="", repr=False)
    remember: bool = False


class CredentialStore:
    @staticmethod
    def _vault():
        # Pick the Windows backend explicitly. Never fall back to a file backend.
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring()

    def read(self, account: str) -> str:
        return self._vault().get_password(CREDENTIAL_SERVICE, account) or ""

    def save(self, account: str, password: str) -> None:
        self._vault().set_password(CREDENTIAL_SERVICE, account, password)

    def remove(self, account: str) -> None:
        vault = self._vault()
        if vault.get_password(CREDENTIAL_SERVICE, account) is not None:
            vault.delete_password(CREDENTIAL_SERVICE, account)


@dataclass(frozen=True)
class InboxScan:
    uid_validity: int
    uids: tuple[int, ...]
    folder_id: str = "inbox"


class GmailInbox:
    _session: imaplib.IMAP4_SSL

    def __enter__(self):
        self._session = imaplib.IMAP4_SSL(
            HOST, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT
        )
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        # End the session without CLOSE/EXPUNGE or another socket wait.
        with suppress(OSError):
            self._session.shutdown()

    def authenticate(self, account: str, password: str) -> None:
        try:
            self._session.login(account, password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise AppPasswordRequired(
                "Gmail rejected the sign-in. Check the address and app password."
            ) from None

    def list_folders(self) -> tuple[Folder, ...]:
        status, result = self._session.list()
        if status != "OK" or result is None:
            raise RefreshError("Gmail did not return its folder list.")
        folders = []
        for entry in result:
            if entry is None:
                continue
            line, literal = entry if isinstance(entry, tuple) else (entry, None)
            # A literal mailbox name can leave a separate empty trailer.
            if line == b"":
                continue
            match = re.fullmatch(rb'\(([^)]*)\) (?:NIL|"(?:\\.|[^"])*") (.+)', line)
            if match is None:
                raise RefreshError("Gmail returned an invalid folder list.")
            flags, wire_name = match.groups()
            attributes = set(flags.lower().split())
            is_trash = rb"\trash" in attributes
            is_junk = rb"\junk" in attributes
            is_sent = rb"\sent" in attributes
            if rb"\noselect" in attributes or (
                not (is_trash or is_junk or is_sent)
                and SYSTEM_FOLDER_FLAGS.intersection(attributes)
            ):
                continue
            if literal is not None:
                wire_name = literal
            elif wire_name.startswith(b'"') and wire_name.endswith(b'"'):
                wire_name = re.sub(rb'\\(["\\])', rb"\1", wire_name[1:-1])
            name = wire_name.decode("ascii")
            if not name.isprintable():
                raise RefreshError("Gmail returned an invalid folder name.")
            if is_trash:
                folders.append(Folder(LABEL_PREFIX + name, "Trash", role="trash"))
                continue
            if is_junk:
                folders.append(
                    Folder(
                        LABEL_PREFIX + name, "Gmail Spam", role="junk"
                    )
                )
                continue
            if is_sent:
                folders.append(Folder(LABEL_PREFIX + name, "Gmail Sent", role="sent"))
                continue
            upper_name = name.upper()
            if upper_name == "INBOX" or upper_name.startswith(
                ("[GMAIL]", "[GOOGLEMAIL]")
            ):
                continue
            folders.append(Folder(LABEL_PREFIX + name, _decode_label(name)))
        return tuple(sorted(folders, key=lambda folder: folder.name.casefold()))

    def create_folder(self, name: str) -> tuple[Folder, ...]:
        if not name or not name.isprintable() or "/" in name or "\\" in name:
            raise MailboxRejected(
                "Enter a flat folder name without slashes or controls."
            )
        if name.upper().startswith(("[GMAIL]", "[GOOGLEMAIL]")) or name.casefold() in (
            "inbox",
            "drafts",
            "sent",
            "trash",
        ):
            raise MailboxRejected(
                "Choose a name that is not reserved for a mail folder."
            )
        folder_id = LABEL_PREFIX + _encode_label(name)
        if folder_id in {folder.id for folder in self.list_folders()}:
            raise MailboxRejected("A Gmail folder with that name already exists.")
        try:
            status, _ = self._session.create(_mailbox(folder_id))
        except (OSError, imaplib.IMAP4.error):
            status = ""
        if status == "NO":
            raise MailboxRejected("Gmail rejected the folder creation.")
        unknown = MailboxOutcomeUnknown(
            "Folder creation outcome unknown. Refresh and check Gmail before trying again."
        )
        if status == "OK":
            try:
                folders = self.list_folders()
            except (RefreshError, OSError, imaplib.IMAP4.error, ValueError):
                raise unknown from None
            if folder_id in {folder.id for folder in folders}:
                return folders
        raise unknown

    def move(
        self, source: str, destination: str, uid_validity: int, uids: tuple[int, ...]
    ) -> dict[int, MoveState]:
        if source == destination or not uids or any(uid <= 0 for uid in uids):
            raise RefreshError("Choose Gmail messages and a different destination.")
        status, capabilities = self._session.capability()
        if (
            status != "OK"
            or not capabilities
            or capabilities[0] is None
            or b"MOVE" not in capabilities[0].upper().split()
        ):
            raise MailboxRejected("This Gmail IMAP session does not support UID MOVE.")
        if self._select(source, readonly=False) != uid_validity:
            raise MailboxRejected("Gmail’s folder identifiers changed. Refresh first.")
        uid_set = ",".join(map(str, uids))
        identities = self._message_ids(uid_set)
        if set(identities) != set(uids):
            raise MailboxRejected(
                "Some selected messages left the folder. Refresh first."
            )
        message_ids = set(identities.values())
        target = _mailbox(destination)
        unknown = MailboxOutcomeUnknown(
            "Move outcome unknown. Refresh both folders and check Gmail before trying again."
        )
        try:
            self._session.uid("MOVE", uid_set, target)
            self._select(destination, readonly=True)
            in_destination = self._find_messages(message_ids)
            self._select(source, readonly=True)
            in_source = self._find_messages(message_ids)
        except (RefreshError, OSError, imaplib.IMAP4.error, ValueError):
            raise unknown from None
        membership: dict[tuple[bool, bool], MoveState] = {
            (False, True): "moved",
            (True, False): "still in source",
            (True, True): "in both folders",
            (False, False): "missing from both folders",
        }
        return {
            uid: membership[identity in in_source, identity in in_destination]
            for uid, identity in identities.items()
        }

    def set_read(
        self, folder_id: str, uid_validity: int, uids: tuple[int, ...], is_read: bool
    ) -> dict[int, GmailReadState]:
        if self._select(folder_id, readonly=False) != uid_validity:
            raise MailboxRejected("Gmail’s folder identifiers changed. Refresh first.")
        uid_set = ",".join(map(str, uids))
        before = self._read_states(uid_set)
        if not set(uids).issubset(before):
            raise MailboxRejected(
                "Some selected messages left the folder. Refresh first."
            )
        changes = [str(uid) for uid in uids if before[uid].is_read != is_read]
        if not changes:
            return {uid: before[uid] for uid in uids}
        operation = "+FLAGS.SILENT" if is_read else "-FLAGS.SILENT"
        try:
            self._session.uid("STORE", ",".join(changes), operation, r"(\Seen)")
            if self._select(folder_id, readonly=True) != uid_validity:
                raise RefreshError("Gmail’s folder identifiers changed.")
            after = self._read_states(uid_set)
        except (RefreshError, OSError, imaplib.IMAP4.error, ValueError):
            raise MailboxOutcomeUnknown(
                "Read status outcome unknown. Refresh the folder and check Gmail before trying again."
            ) from None
        return {
            uid: after[uid]
            for uid in uids
            if uid in after
            and after[uid].gmail_message_id == before[uid].gmail_message_id
        }

    def _read_states(self, uid_set: str) -> dict[int, GmailReadState]:
        status, response = self._session.uid("FETCH", uid_set, "(UID FLAGS X-GM-MSGID)")
        if status != "OK" or response is None:
            raise RefreshError("Gmail did not return the selected read flags.")
        states = {}
        for entry in response:
            if not isinstance(entry, bytes):
                continue
            uid = re.search(rb"\bUID (\d+)\b", entry)
            flags = re.search(rb"\bFLAGS \(([^)]*)\)", entry)
            identity = re.search(rb"\bX-GM-MSGID (\d+)\b", entry)
            if uid and flags and identity:
                states[int(uid[1])] = GmailReadState(
                    identity[1].decode("ascii"), rb"\Seen" in flags[1].split()
                )
        return states

    def _message_ids(self, uid_set: str) -> dict[int, int]:
        status, response = self._session.uid("FETCH", uid_set, "(UID X-GM-MSGID)")
        if status != "OK" or response is None:
            raise RefreshError("Gmail did not return the selected message identities.")
        identities = {}
        for entry in response:
            if not isinstance(entry, bytes):
                continue
            uid = re.search(rb"\bUID (\d+)\b", entry)
            message_id = re.search(rb"\bX-GM-MSGID (\d+)\b", entry)
            if uid and message_id:
                identities[int(uid[1])] = int(message_id[1])
        return identities

    def _find_messages(self, message_ids: set[int]) -> set[int]:
        # A Gmail message ID remains stable when its mailbox-scoped UID changes.
        return {
            message_id
            for message_id in sorted(message_ids)
            if self._search("X-GM-MSGID", str(message_id))
        }

    def _select(self, folder_id: str, *, readonly: bool) -> int:
        status, _ = self._session.select(_mailbox(folder_id), readonly=readonly)
        if status != "OK":
            raise RefreshError("Gmail did not open the folder.")
        _, validity = self._session.response("UIDVALIDITY")
        if not validity or not validity[0] or not validity[0].isdigit():
            raise RefreshError("Gmail did not provide a valid folder UIDVALIDITY.")
        uid_validity = int(validity[0])
        if uid_validity <= 0:
            raise RefreshError("Gmail returned an invalid folder identifier.")
        return uid_validity

    def _search(self, *criteria: str) -> tuple[int, ...]:
        status, result = self._session.uid("SEARCH", None, *criteria)
        if status != "OK" or not result or result[0] is None:
            raise RefreshError("Gmail did not return the folder message list.")
        uids = tuple(sorted({int(value) for value in result[0].split()}, reverse=True))
        if any(uid <= 0 for uid in uids):
            raise RefreshError("Gmail returned an invalid message identifier.")
        return uids

    def scan(self, folder_id: str = "inbox") -> InboxScan:
        uid_validity = self._select(folder_id, readonly=True)
        return InboxScan(uid_validity, self._search("ALL"), folder_id)

    def find_sent(self, folder_id: str, message_id: str) -> str | None:
        epoch = self._select(folder_id, readonly=True)
        uids = self._search("HEADER", "Message-ID", _quoted(message_id))
        scan = InboxScan(epoch, uids, folder_id)
        matches = []
        # IMAP HEADER search is a substring match. Verify the complete header.
        for uid in uids:
            message = self._fetch(scan, uid)
            if message and message.summary.internet_message_id == message_id:
                matches.append(message.summary.gmail_message_id)
        return matches[0] if len(matches) == 1 else None

    def batches(
        self, scan: InboxScan, cancelled: Event
    ) -> Iterator[list[tuple[int, CachedMessage]]]:
        for offset in range(0, len(scan.uids), BATCH_SIZE):
            batch = []
            for uid in scan.uids[offset : offset + BATCH_SIZE]:
                if cancelled.is_set():
                    return
                message = self._fetch(scan, uid)
                if message is not None:
                    batch.append((uid, message))
            yield batch

    def _fetch(self, scan: InboxScan, uid: int) -> CachedMessage | None:
        # PEEK and EXAMINE keep Gmail's read flags and membership untouched.
        fields = (
            f"(UID FLAGS X-GM-MSGID INTERNALDATE RFC822.SIZE "
            f"BODY.PEEK[]<0.{MAX_MESSAGE_BYTES}>)"
        )
        status, response = self._session.uid("FETCH", str(uid), fields)
        if status != "OK" or response is None:
            raise RefreshError("Gmail could not download a folder message.")
        if response == [None]:
            # The UID can disappear between SEARCH and FETCH.
            return None
        literals = [part for part in response if isinstance(part, tuple)]
        if len(literals) != 1:
            raise RefreshError("Gmail returned an incomplete message response.")
        metadata, raw = literals[0]
        # IMAP can return attributes either before the literal or in its trailer.
        trailer = b" ".join(part for part in response if isinstance(part, bytes))
        metadata += b" " + trailer
        remote_uid = re.search(rb"\bUID (\d+)\b", metadata)
        size = re.search(rb"\bRFC822\.SIZE (\d+)\b", metadata)
        date = re.search(rb'\bINTERNALDATE "([^"]+)"', metadata)
        flags = re.search(rb"\bFLAGS \(([^)]*)\)", metadata)
        identity = re.search(rb"\bX-GM-MSGID (\d+)\b", metadata)
        if (
            remote_uid is None
            or int(remote_uid[1]) != uid
            or size is None
            or date is None
            or flags is None
        ):
            raise RefreshError("Gmail returned incomplete message metadata.")
        size_bytes = int(size[1])
        if len(raw) != min(size_bytes, MAX_MESSAGE_BYTES):
            raise RefreshError("Gmail returned an incomplete message download.")
        received = parsedate_to_datetime(date[1].decode("ascii").replace("-", " ", 2))
        message_id = f"{scan.uid_validity}:{uid}"
        if scan.folder_id != "inbox":
            message_id = f"{scan.folder_id}:{message_id}"
        return decode_message(
            message_id,
            raw,
            received,
            rb"\Seen" in flags[1].split(),
            size_bytes > MAX_MESSAGE_BYTES,
            gmail_message_id=identity[1].decode("ascii") if identity else None,
        )


def decode_message(
    message_id: str,
    raw: bytes,
    received: datetime,
    is_read: bool,
    oversized: bool,
    *,
    gmail_message_id: str | None = None,
) -> CachedMessage:
    mail = BytesParser(policy=policy.default).parsebytes(raw, headersonly=oversized)

    def addresses(name: str) -> tuple[str, ...]:
        return tuple(
            str(address)
            for address in getattr(mail[name], "addresses", ())
            if address.username
        )

    def message_ids(name: str) -> tuple[str, ...]:
        value = str(mail[name] or "")
        pattern = r"<[^\x00-\x20\x7f<>@]+@[^\x00-\x20\x7f<>@]+>"
        return tuple(token for token in re.findall(pattern, value) if token.isascii())

    date = received
    try:
        header_date = parsedate_to_datetime(str(mail["Date"]))
        if header_date.tzinfo is not None:
            date = header_date
    except (ValueError, OverflowError):
        pass
    summary = MessageSummary(
        message_id,
        str(mail["From"] or ""),
        addresses("To"),
        str(mail["Subject"] or ""),
        date,
        is_read,
        cc=addresses("Cc"),
        bcc=addresses("Bcc"),
        reply_to=", ".join(addresses("Reply-To")) or None,
        internet_message_id=next(iter(message_ids("Message-ID")), None),
        references=message_ids("References"),
        gmail_message_id=gmail_message_id,
    )
    if oversized:
        return CachedMessage(summary, None, "Body exceeds the 2 MiB download limit.")
    try:
        text = extract_body(mail)
    except (LookupError, ValueError, RecursionError):
        return CachedMessage(summary, None, "Could not decode the message body.")
    if text is None:
        return CachedMessage(summary, None, "No supported text body was found.")
    return CachedMessage(summary, text)
