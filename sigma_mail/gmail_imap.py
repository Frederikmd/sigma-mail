"""Read-only Gmail IMAP adapter and plain-text decoding for the Inbox cache."""

import imaplib
import re
import ssl
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from threading import Event

from .inbox_cache import CachedMessage
from .models import MessageSummary

HOST = "imap.gmail.com"
PORT = 993
TIMEOUT = 10
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
BATCH_SIZE = 16
CREDENTIAL_SERVICE = "Sigma Mail Gmail IMAP"


class RefreshError(Exception):
    """An IMAP error safe to present without server replies or credentials."""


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


@dataclass(frozen=True)
class InboxScan:
    uid_validity: int
    uids: tuple[int, ...]


class GmailInbox:
    _session: imaplib.IMAP4_SSL

    def __enter__(self):
        self._session = imaplib.IMAP4_SSL(
            HOST, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT
        )
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        # End the read-only session without CLOSE/EXPUNGE or another socket wait.
        self._session.shutdown()

    def authenticate(self, account: str, password: str) -> None:
        try:
            self._session.login(account, password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise RefreshError(
                "Gmail rejected the sign-in. Check the address and app password."
            ) from None

    def scan(self) -> InboxScan:
        status, _ = self._session.select("INBOX", readonly=True)
        if status != "OK":
            raise RefreshError("Gmail did not open Inbox.")
        _, validity = self._session.response("UIDVALIDITY")
        if not validity or not validity[0] or not validity[0].isdigit():
            raise RefreshError("Gmail did not provide a valid Inbox UIDVALIDITY.")
        status, result = self._session.uid("SEARCH", None, "ALL")
        if status != "OK" or not result or result[0] is None:
            raise RefreshError("Gmail did not return the Inbox message list.")
        uids = tuple(sorted({int(value) for value in result[0].split()}, reverse=True))
        uid_validity = int(validity[0])
        if uid_validity <= 0 or any(uid <= 0 for uid in uids):
            raise RefreshError("Gmail returned an invalid Inbox identifier.")
        return InboxScan(uid_validity, uids)

    def batches(
        self, scan: InboxScan, cancelled: Event
    ) -> Iterator[list[tuple[int, CachedMessage]]]:
        for offset in range(0, len(scan.uids), BATCH_SIZE):
            batch = []
            for uid in scan.uids[offset : offset + BATCH_SIZE]:
                if cancelled.is_set():
                    return
                message = self._fetch(scan.uid_validity, uid)
                if message is not None:
                    batch.append((uid, message))
            yield batch

    def _fetch(self, uid_validity: int, uid: int) -> CachedMessage | None:
        # PEEK and EXAMINE keep Gmail's read flags and membership untouched.
        fields = (
            f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{MAX_MESSAGE_BYTES}>)"
        )
        status, response = self._session.uid("FETCH", str(uid), fields)
        if status != "OK" or response is None:
            raise RefreshError("Gmail could not download an Inbox message.")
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
        return decode_message(
            f"{uid_validity}:{uid}",
            raw,
            received,
            rb"\Seen" in flags[1].split(),
            size_bytes > MAX_MESSAGE_BYTES,
        )


def decode_message(
    message_id: str, raw: bytes, received: datetime, is_read: bool, oversized: bool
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
    )
    if oversized:
        return CachedMessage(summary, None, "Body exceeds the 2 MiB download limit.")
    body = mail.get_body(preferencelist=("plain",))
    if body is None:
        return CachedMessage(summary, None, "No supported plain-text body was found.")
    try:
        text = body.get_content(errors="replace")
    except (LookupError, ValueError):
        return CachedMessage(summary, None, "Could not decode the plain-text body.")
    return CachedMessage(summary, text)
