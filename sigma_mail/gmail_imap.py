"""Gmail mailbox access and plain-text message decoding."""

import base64
import imaplib
import logging
import re
import ssl
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from threading import Event
from time import monotonic
from typing import Literal

from .action_trace import TimedIMAP4SSL, imap_call
from .inbox_cache import OVERSIZED_BODY, PENDING_BODY, CachedMessage
from .mail_body import extract_body
from .models import Folder, GmailReadState, MessageSummary

HOST = "imap.gmail.com"
PORT = 993
CONNECT_TIMEOUT = 10
TIMEOUT = 25
MAILBOX_SCAN_TIMEOUT = 30
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
BATCH_SIZE = 16
HEADER_PREVIEW_LIMIT = 32
LARGE_FOLDER_THRESHOLD = 512
MAX_HEADER_BYTES = 32 * 1024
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
logger = logging.getLogger(__name__)


def _expand_uid_set(value: bytes, limit: int) -> list[int]:
    uids = []
    for part in value.split(b","):
        if not re.fullmatch(rb"[1-9]\d{0,9}(?::[1-9]\d{0,9})?", part):
            return []
        endpoints = part.split(b":")
        first, last = int(endpoints[0]), int(endpoints[-1])
        if max(first, last) > 2**32 - 1 or len(uids) + abs(last - first) + 1 > limit:
            return []
        step = 1 if first <= last else -1
        uids.extend(range(first, last + step, step))
    return uids


class RefreshError(Exception):
    """An IMAP error safe to present without server replies or credentials."""


class BulkSyncPaused(RefreshError):
    """Gmail reported throttling and the background IMAP cooldown is active."""


class GmailIMAPConnection(TimedIMAP4SSL):
    on_throttled: Callable[[], None] | None = None
    before_send: Callable[[], None] | None = None

    def send(self, data: bytes) -> None:
        if self.before_send is not None:
            self.before_send()
        super().send(data)

    def _get_response(self):
        line = super()._get_response()
        # Inspect only protocol status responses, never FETCH literals or metadata.
        # Let imaplib finish the command so we can use its result, including writes.
        if self.on_throttled is not None and line and re.match(
            rb"^(?:\*|[A-Z0-9]+) (?:OK|NO|BAD|BYE) (?:[^\r\n]* )?\[THROTTL(?:ED|ING)\](?: |$)",
            line, re.IGNORECASE,
        ):
            self.on_throttled()
        return line


class MailboxScanTimeout(TimeoutError):
    def __init__(self, step: str) -> None:
        super().__init__(step)
        self.step = step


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


@dataclass(frozen=True)
class MoveVerification:
    states: dict[int, MoveState]
    destination_epoch: int
    copies: dict[int, tuple[int, GmailReadState]]


class GmailInbox:
    _session: GmailIMAPConnection

    def __enter__(self):
        self._session = GmailIMAPConnection(
            HOST, PORT, ssl_context=ssl.create_default_context(), timeout=CONNECT_TIMEOUT
        )
        self._session.socket().settimeout(TIMEOUT)
        return self

    def configure_throttle(self, on_throttled, before_send=None) -> None:
        self._session.on_throttled = on_throttled
        self._session.before_send = before_send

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
            if self._session.before_send is not None:
                self._session.before_send()
            raise AppPasswordRequired(
                "Gmail rejected the sign-in. Check the address and app password."
            ) from None

    def list_folders(self) -> tuple[Folder, ...]:
        status, result = imap_call("LIST", self._session.list)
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
        unknown = MailboxOutcomeUnknown(
            "Folder creation outcome unknown. Refresh and check Gmail before trying again."
        )
        try:
            status, _ = imap_call("CREATE", self._session.create, _mailbox(folder_id))
        except (OSError, imaplib.IMAP4.error) as error:
            raise unknown from error
        if status == "NO":
            raise MailboxRejected("Gmail rejected the folder creation.")
        if status == "OK":
            try:
                folders = self.list_folders()
            except (RefreshError, OSError, imaplib.IMAP4.error, ValueError) as error:
                raise unknown from error
            if folder_id in {folder.id for folder in folders}:
                return folders
        raise unknown

    def move(
        self, source: str, destination: str, uid_validity: int, uids: tuple[int, ...],
        *, known_states: dict[int, GmailReadState] | None = None,
    ) -> MoveVerification:
        if source == destination or not uids or any(uid <= 0 for uid in uids):
            raise RefreshError("Choose Gmail messages and a different destination.")
        started = monotonic()
        if "MOVE" not in self._session.capabilities:
            _, capabilities = self._session.response("CAPABILITY")
            status = "OK"
            if not capabilities or not capabilities[0] or b"MOVE" not in capabilities[0].upper().split():
                status, capabilities = imap_call("CAPABILITY", self._session.capability)
            if (
                status != "OK" or not capabilities or not capabilities[0]
                or b"MOVE" not in capabilities[0].upper().split()
            ):
                raise MailboxRejected("This Gmail IMAP session does not support UID MOVE.")
        if self._select(source, readonly=False) != uid_validity:
            raise MailboxRejected("Gmail’s folder identifiers changed. Refresh first.")
        uid_set = ",".join(map(str, uids))
        # UIDVALIDITY plus a mailbox UID identifies the same message as in
        # the cache. An old cache without Gmail IDs still needs a source FETCH.
        source_states = self._selected_states(uids, known_states)
        if set(source_states) != set(uids):
            raise MailboxRejected(
                "Some selected messages left the folder. Refresh first."
            )
        identities = {uid: int(state.gmail_message_id) for uid, state in source_states.items()}
        message_ids = set(identities.values())
        target = _mailbox(destination)
        unknown = MailboxOutcomeUnknown(
            "Move outcome unknown. Refresh both folders and check Gmail before trying again."
        )
        logger.info("Gmail MOVE issuing command (preflight=%.2fs).", monotonic() - started)
        try:
            started = monotonic()
            self._session.response("COPYUID")  # Clear any older response code.
            status, _ = imap_call("UID MOVE", self._session.uid, "MOVE", uid_set, target)
            _, copy_uid = self._session.response("COPYUID")
            confirmed = None
            if status == "OK":
                confirmed = self._confirmed_move(copy_uid, source_states)
                if confirmed is not None:
                    logger.info("Gmail MOVE confirmed by COPYUID (command=%.2fs).", monotonic() - started)
                    if source_states is not known_states:
                        return confirmed
            if confirmed is None:
                logger.info("Gmail MOVE reading back memberships (command=%.2fs).", monotonic() - started)
            if status != "OK":
                in_source = self._find_messages(message_ids)
            destination_epoch = self._select(destination, readonly=True)
            if confirmed is not None and destination_epoch == confirmed.destination_epoch:
                destination_uids = ",".join(str(uid) for uid, _ in confirmed.copies.values())
                states = self._read_states(destination_uids)
                if all(
                    uid in states and states[uid].gmail_message_id == expected.gmail_message_id
                    for uid, expected in confirmed.copies.values()
                ):
                    return MoveVerification(
                        confirmed.states, destination_epoch,
                        {source_uid: (uid, states[uid]) for source_uid, (uid, _) in confirmed.copies.items()},
                    )
            copies_by_identity = self._move_destination_states(message_ids, recent_first=status == "OK")
            if status == "OK":
                # Tagged OK confirms source removal. Look up the source again
                # only if the destination failed to account for every message.
                in_source = {}
                if message_ids != copies_by_identity.keys():
                    if self._select(source, readonly=True) != uid_validity:
                        raise RefreshError("Gmail’s source folder identifiers changed.")
                    in_source = self._find_messages(message_ids)
        except (RefreshError, OSError, imaplib.IMAP4.error, ValueError, KeyError) as error:
            raise unknown from error
        membership: dict[tuple[bool, bool], MoveState] = {
            (False, True): "moved",
            (True, False): "still in source",
            (True, True): "in both folders",
            (False, False): "missing from both folders",
        }
        states = {
            uid: membership[identity in in_source, identity in copies_by_identity]
            for uid, identity in identities.items()
        }
        copies = {
            uid: copies_by_identity[identity] for uid, identity in identities.items()
            if identity in copies_by_identity
        }
        return MoveVerification(states, destination_epoch, copies)

    def _move_destination_states(
        self, message_ids: set[int], *, recent_first: bool,
    ) -> dict[int, tuple[int, GmailReadState]]:
        copies = {}
        if recent_first:
            _, exists = self._session.response("EXISTS")
            if exists and exists[-1] and exists[-1].isdigit() and int(exists[-1]) > 0:
                last = int(exists[-1])
                first = max(1, last - 63)
                status, rows = imap_call(
                    "FETCH destination flags", self._session.fetch,
                    f"{first}:{last}", "(UID FLAGS X-GM-MSGID)",
                )
                if status == "OK" and rows is not None:
                    for uid, state in self._parse_read_states(rows).items():
                        identity = int(state.gmail_message_id)
                        if identity in message_ids:
                            if identity in copies:
                                raise RefreshError("Gmail returned multiple copies in one folder.")
                            copies[identity] = (uid, state)
        missing = self._find_messages(message_ids - copies.keys())
        if missing:
            states = self._read_states(",".join(map(str, missing.values())))
            for identity, uid in missing.items():
                if uid not in states or states[uid].gmail_message_id != str(identity):
                    raise RefreshError("Gmail’s destination message identifiers changed.")
                copies[identity] = (uid, states[uid])
        return copies

    @staticmethod
    def _confirmed_move(
        responses: list[bytes | None], source_states: dict[int, GmailReadState]
    ) -> MoveVerification | None:
        # A successful MOVE completes removal from the source. COPYUID gives
        # the destination identity only when it maps every selected source UID.
        values = {value for value in responses if value is not None}
        if len(values) != 1:
            return None
        fields = next(iter(values)).split()
        if len(fields) != 3 or not re.fullmatch(rb"[1-9]\d{0,9}", fields[0]):
            return None
        epoch = int(fields[0])
        count = len(source_states)
        source_uids = _expand_uid_set(fields[1], count)
        destination_uids = _expand_uid_set(fields[2], count)
        if (
            epoch > 2**32 - 1 or len(source_uids) != count or len(destination_uids) != count
            or set(source_uids) != set(source_states) or len(set(destination_uids)) != count
        ):
            return None
        return MoveVerification(
            {uid: "moved" for uid in source_uids}, epoch,
            {uid: (destination, source_states[uid]) for uid, destination in zip(source_uids, destination_uids)},
        )

    def set_read(
        self, folder_id: str, uid_validity: int, uids: tuple[int, ...], is_read: bool,
        *, known_states: dict[int, GmailReadState] | None = None,
    ) -> dict[int, GmailReadState]:
        if self._select(folder_id, readonly=False) != uid_validity:
            raise MailboxRejected("Gmail’s folder identifiers changed. Refresh first.")
        uid_set = ",".join(map(str, uids))
        before = self._selected_states(uids, known_states)
        if not set(uids).issubset(before):
            raise MailboxRejected(
                "Some selected messages left the folder. Refresh first."
            )
        operation = "+FLAGS" if is_read else "-FLAGS"
        try:
            status, response = imap_call("UID STORE FLAGS", self._session.uid, "STORE", uid_set, operation, r"(\Seen)")
            after = self._parse_read_states(response or [], before) if status == "OK" else {}
            if any(uid not in after or after[uid].is_read != is_read for uid in uids):
                after = self._read_states(uid_set)
        except (RefreshError, OSError, imaplib.IMAP4.error, ValueError) as error:
            raise MailboxOutcomeUnknown(
                "Read status outcome unknown. Refresh the folder and check Gmail before trying again."
            ) from error
        return {
            uid: after[uid]
            for uid in uids
            if uid in after
            and after[uid].gmail_message_id == before[uid].gmail_message_id
        }

    def _selected_states(
        self, uids: tuple[int, ...], known: dict[int, GmailReadState] | None,
    ) -> dict[int, GmailReadState]:
        return known if known is not None and set(uids) == known.keys() else self._read_states(",".join(map(str, uids)))

    def _read_states(self, uid_set: str) -> dict[int, GmailReadState]:
        status, response = imap_call("UID FETCH flags", self._session.uid, "FETCH", uid_set, "(UID FLAGS X-GM-MSGID)")
        if status != "OK" or response is None:
            raise RefreshError("Gmail did not return the selected read flags.")
        return self._parse_read_states(response)

    @staticmethod
    def _parse_read_states(
        response: list, known: dict[int, GmailReadState] | None = None,
    ) -> dict[int, GmailReadState]:
        states = {}
        for entry in response:
            if not isinstance(entry, bytes):
                continue
            uid = re.search(rb"\bUID (\d+)\b", entry)
            flags = re.search(rb"\bFLAGS \(([^)]*)\)", entry)
            identity = re.search(rb"\bX-GM-MSGID (\d+)\b", entry)
            if uid and flags:
                key = int(uid[1])
                previous = known.get(key) if known else None
                gmail_id = identity[1].decode("ascii") if identity else previous.gmail_message_id if previous else None
                if gmail_id is not None:
                    states[key] = GmailReadState(gmail_id, rb"\Seen" in flags[1].split())
        return states

    def _find_messages(self, message_ids: set[int]) -> dict[int, int]:
        # A Gmail message ID remains stable when its mailbox-scoped UID changes.
        matches = {}
        for message_id in sorted(message_ids):
            uids = self._search("X-GM-MSGID", str(message_id))
            if len(uids) > 1:
                raise RefreshError("Gmail returned multiple copies in one folder.")
            if uids:
                matches[message_id] = uids[0]
        return matches

    def _select(self, folder_id: str, *, readonly: bool) -> int:
        command = "EXAMINE" if readonly else "SELECT"
        status, _ = imap_call(command, self._session.select, _mailbox(folder_id), readonly=readonly)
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
        status, result = imap_call("UID SEARCH", self._session.uid, "SEARCH", None, *criteria)
        if status != "OK" or not result or result[0] is None:
            raise RefreshError("Gmail did not return the folder message list.")
        uids = tuple(sorted({int(value) for value in result[0].split()}, reverse=True))
        if any(uid <= 0 for uid in uids):
            raise RefreshError("Gmail returned an invalid message identifier.")
        return uids

    @contextmanager
    def _scan_command(self, step: str, timeout: int) -> Iterator[None]:
        connection = self._session.socket()
        previous = connection.gettimeout()
        connection.settimeout(timeout)
        try:
            yield
        except TimeoutError as error:
            raise MailboxScanTimeout(step) from error
        finally:
            connection.settimeout(previous)

    def scan(
        self, folder_id: str = "inbox", *, on_recent: Callable[[InboxScan], None] | None = None
    ) -> InboxScan:
        with self._scan_command("opening the mailbox", MAILBOX_SCAN_TIMEOUT):
            uid_validity = self._select(folder_id, readonly=True)
        if on_recent is not None:
            _, exists = self._session.response("EXISTS")
            count = int(exists[-1]) if exists and exists[-1] and exists[-1].isdigit() else 0
            if count >= LARGE_FOLDER_THRESHOLD:
                # Sequence numbers are used only to discover recent UIDs. The
                # full UID scan still determines which memberships may be removed.
                first = count - BATCH_SIZE + 1
                with self._scan_command("finding recent message IDs", TIMEOUT):
                    status, rows = self._session.fetch(f"{first}:{count}", "(UID)")
                if status == "OK" and rows:
                    uids = set()
                    for row in rows:
                        if isinstance(row, bytes):
                            sequence = re.match(rb"([1-9]\d*) \(", row)
                            uid = re.search(rb"\bUID ([1-9]\d*)\b", row)
                            if sequence and first <= int(sequence[1]) <= count and uid:
                                uids.add(int(uid[1]))
                    if uids:
                        recent = tuple(sorted(uids, reverse=True)[:BATCH_SIZE])
                        on_recent(InboxScan(uid_validity, recent, folder_id))
        with self._scan_command("listing all message IDs", MAILBOX_SCAN_TIMEOUT):
            uids = self._search("ALL")
        return InboxScan(uid_validity, uids, folder_id)

    def unread_uids(self, cancelled: Event) -> tuple[int, ...]:
        """List unread UIDs in the read-only folder selected by scan()."""
        if cancelled.is_set():
            raise RefreshError("Refresh cancelled.")
        return self._search("UNSEEN")

    def find_sent(self, folder_id: str, message_id: str) -> str | None:
        epoch = self._select(folder_id, readonly=True)
        uids = self._search("HEADER", "Message-ID", _quoted(message_id))
        scan = InboxScan(epoch, uids, folder_id)
        matches = []
        # IMAP HEADER search is a substring match. Verify the complete header.
        for uid in uids:
            for _, message in self._fetch_batch(scan, (uid,)):
                if message.summary.internet_message_id == message_id:
                    matches.append(message.summary.gmail_message_id)
        return matches[0] if len(matches) == 1 else None

    def batches(
        self, scan: InboxScan, cancelled: Event
    ) -> Iterator[list[tuple[int, CachedMessage]]]:
        for offset in range(0, len(scan.uids), BATCH_SIZE):
            if cancelled.is_set():
                return
            requested = scan.uids[offset : offset + BATCH_SIZE]
            batch = self._fetch_batch(scan, requested)
            if batch:
                yield batch

    def _fetch_batch(
        self, scan: InboxScan, requested: tuple[int, ...], *, headers_only: bool = False
    ) -> list[tuple[int, CachedMessage]]:
        # PEEK and EXAMINE keep Gmail's read flags and membership untouched.
        section = "HEADER" if headers_only else ""
        limit = MAX_HEADER_BYTES if headers_only else MAX_MESSAGE_BYTES
        fields = (
            f"(UID FLAGS X-GM-MSGID INTERNALDATE RFC822.SIZE "
            f"BODY.PEEK[{section}]<0.{limit}>)"
        )
        literal = rb"\bBODY\[" + section.encode("ascii") + rb"\](?:<0>)? \{\d+\}$"
        status, response = imap_call(
            "UID FETCH headers" if headers_only else "UID FETCH message",
            self._session.uid, "FETCH", ",".join(map(str, requested)), fields,
        )
        if status != "OK" or response is None:
            raise RefreshError("Gmail could not download a folder message.")
        expected = set(requested)
        downloaded = {}
        parts = iter(response)
        for part in parts:
            if not isinstance(part, tuple):
                # imaplib includes unsolicited flag updates and a placeholder for no results.
                continue
            header, raw = part
            # imaplib returns a literal tuple followed by that message's trailer.
            trailer = next(parts, None)
            if (
                not re.search(literal, header, re.IGNORECASE)
                or not isinstance(trailer, bytes)
                or not trailer.rstrip().endswith(b")")
                or re.match(rb"\d+\s+\(", trailer.lstrip())
            ):
                raise RefreshError("Gmail returned an incomplete message response.")
            uid, message = self._decode_fetch(
                scan, header + b" " + trailer, raw, headers_only=headers_only
            )
            if uid not in expected or uid in downloaded:
                raise RefreshError("Gmail returned an unexpected message identifier.")
            downloaded[uid] = message
        return [(uid, downloaded[uid]) for uid in requested if uid in downloaded]

    def preview_headers(self, scan: InboxScan, missing: tuple[int, ...]) -> list[tuple[int, CachedMessage]]:
        return self._fetch_batch(scan, missing[:HEADER_PREVIEW_LIMIT], headers_only=True)

    @staticmethod
    def _decode_fetch(
        scan: InboxScan, metadata: bytes, raw: bytes, *, headers_only: bool
    ) -> tuple[int, CachedMessage]:
        remote_uid = re.search(rb"\bUID (\d+)\b", metadata)
        size = re.search(rb"\bRFC822\.SIZE (\d+)\b", metadata)
        date = re.search(rb'\bINTERNALDATE "([^"]+)"', metadata)
        flags = re.search(rb"\bFLAGS \(([^)]*)\)", metadata)
        identity = re.search(rb"\bX-GM-MSGID (\d+)\b", metadata)
        if (
            remote_uid is None
            or size is None
            or date is None
            or flags is None
        ):
            raise RefreshError("Gmail returned incomplete message metadata.")
        size_bytes = int(size[1])
        if (headers_only and len(raw) > MAX_HEADER_BYTES) or (
            not headers_only and len(raw) != min(size_bytes, MAX_MESSAGE_BYTES)
        ):
            raise RefreshError("Gmail returned an incomplete message download.")
        received = parsedate_to_datetime(date[1].decode("ascii").replace("-", " ", 2))
        uid = int(remote_uid[1])
        message_id = f"{scan.uid_validity}:{uid}"
        if scan.folder_id != "inbox":
            message_id = f"{scan.folder_id}:{message_id}"
        return uid, decode_message(
            message_id,
            raw,
            received,
            rb"\Seen" in flags[1].split(),
            size_bytes > MAX_MESSAGE_BYTES,
            gmail_message_id=identity[1].decode("ascii") if identity else None,
            headers_only=headers_only,
        )


def decode_message(
    message_id: str,
    raw: bytes,
    received: datetime,
    is_read: bool,
    oversized: bool,
    *,
    gmail_message_id: str | None = None,
    headers_only: bool = False,
) -> CachedMessage:
    mail = BytesParser(policy=policy.default).parsebytes(raw, headersonly=oversized or headers_only)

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
    if headers_only:
        return CachedMessage(summary, None, PENDING_BODY)
    if oversized:
        return CachedMessage(summary, None, OVERSIZED_BODY)
    try:
        text = extract_body(mail)
    except (LookupError, ValueError, RecursionError):
        return CachedMessage(summary, None, "Could not decode the message body.")
    if text is None:
        return CachedMessage(summary, None, "No supported text body was found.")
    return CachedMessage(summary, text)
