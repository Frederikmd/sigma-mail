"""Coordinate the network and SQLite workers for manual Inbox refresh."""

import imaplib
import sqlite3
import ssl
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from uuid import uuid4

from .gmail_imap import Access, CredentialStore, GmailInbox, RefreshError
from .gmail_smtp import (
    SMTPPreflightError,
    UNCERTAIN_MESSAGE,
    gmail_session,
    prepare_message,
    submit,
)
from .inbox_cache import DraftConflict, InboxCache, InboxSnapshot, SubmissionBlocked
from .models import ContentResult, Draft, DraftSaved, FieldError, SendResult
from .models import StorageFailure, Submission
from .validation import validate_submission


class InboxService:
    def __init__(
        self,
        path: Path,
        connect: Callable[[], GmailInbox] = GmailInbox,
    ) -> None:
        self._path = path
        self._connect = connect
        self._credentials = CredentialStore()
        self._network = ThreadPoolExecutor(max_workers=1, thread_name_prefix="imap")
        self._smtp = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smtp")
        self._storage = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self._repository: InboxCache | None = None
        self._session_access = Access("")
        self._cancelled = Event()

    def _cache(self) -> InboxCache:
        if self._repository is None:
            self._repository = InboxCache(self._path)
        return self._repository

    def snapshot(self) -> Future[InboxSnapshot]:
        return self._storage.submit(lambda: self._cache().snapshot())

    def read_draft(self, draft_id: str) -> Future[Draft | None | StorageFailure]:
        def read() -> Draft | None | StorageFailure:
            try:
                return self._cache().read_draft(draft_id)
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("Could not read the draft from local storage.")

        return self._storage.submit(read)

    def save_draft(self, draft: Draft) -> Future[DraftSaved | StorageFailure]:
        def save() -> DraftSaved | StorageFailure:
            try:
                return self._cache().save_draft(draft)
            except DraftConflict as error:
                return StorageFailure(str(error))
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("Could not write the draft to local storage.")

        return self._storage.submit(save)

    def send_draft(
        self, draft: Draft, previous: Draft | None
    ) -> Future[SendResult | FieldError]:
        return self._smtp.submit(self._send_draft, draft, previous)

    def _send_draft(
        self, draft: Draft, previous: Draft | None
    ) -> SendResult | FieldError:
        recipients = validate_submission(draft)
        if isinstance(recipients, FieldError):
            return recipients
        saved = None
        attempt_id = str(uuid4())
        try:
            account = self._storage.submit(lambda: self._cache().account).result()
            if not account:
                return SendResult(
                    error="Connect to Gmail from the mailbox before sending."
                )
            draft = replace(draft, sender=account)
            self._storage.submit(
                lambda: self._cache().save_for_send(draft, previous)
            ).result()
            saved = draft
            addresses, data = prepare_message(account, draft, recipients)
            try:
                password = self._password_for(Access(account))
            except RefreshError as error:
                return SendResult(error=str(error), saved_draft=saved)
            if not password:
                return SendResult(
                    error="Select Connect to Gmail and enter an app password.",
                    saved_draft=saved,
                )
            with gmail_session(account, password) as session:
                self._storage.submit(
                    lambda: self._cache().begin_submission(attempt_id, draft)
                ).result()
                try:
                    outcome = submit(session, account, addresses, data)
                except Exception:
                    outcome = Submission("uncertain", UNCERTAIN_MESSAGE)
        except SubmissionBlocked as error:
            return SendResult(error=str(error), saved_draft=saved, blocked=True)
        except DraftConflict as error:
            return SendResult(error=str(error), saved_draft=saved)
        except SMTPPreflightError as error:
            return SendResult(error=str(error), saved_draft=saved)
        except (sqlite3.Error, OSError):
            return SendResult(
                error="Could not save the submission locally.", saved_draft=saved
            )
        except (ValueError, UnicodeError):
            return SendResult(
                error="Could not prepare this message for SMTP.", saved_draft=saved
            )

        try:
            self._storage.submit(
                lambda: self._cache().record_submission(attempt_id, outcome)
            ).result()
        except (sqlite3.Error, OSError):
            return SendResult(
                submission=outcome,
                error="Could not record the outcome locally. Check Gmail Sent before sending again.",
                saved_draft=saved,
                blocked=True,
            )
        return SendResult(
            submission=outcome,
            saved_draft=saved,
            blocked=outcome.state != "failed",
        )

    def read_body(self, message_id: str) -> Future[ContentResult]:
        def read() -> ContentResult:
            try:
                return self._cache().read_body(message_id)
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure(
                    "Could not read the message from the local cache."
                )

        return self._storage.submit(read)

    def refresh(self, access: Access, progress: Callable[[str], None]) -> Future[str]:
        self._cancelled.clear()
        return self._network.submit(self._refresh, access, progress)

    def _password_for(self, access: Access) -> str:
        if access.password:
            return access.password
        session_access = self._session_access
        if session_access.account == access.account:
            return session_access.password
        try:
            return self._credentials.read(access.account)
        except Exception:
            raise RefreshError(
                "Could not open Windows Credential Locker. Enter an app password."
            ) from None

    def _refresh(self, access: Access, progress: Callable[[str], None]) -> str:
        try:
            account = self._storage.submit(lambda: self._cache().account).result()
            if account and account != access.account:
                raise RefreshError("This cache belongs to a different Gmail account.")
            password = self._password_for(access)
            if not password:
                raise RefreshError("Select Connect and enter a Gmail app password.")
            if self._cancelled.is_set():
                return "Refresh cancelled."

            with self._connect() as inbox:
                try:
                    inbox.authenticate(access.account, password)
                except RefreshError:
                    self._session_access = Access("")
                    raise
                self._session_access = Access(access.account, password)
                if self._cancelled.is_set():
                    return "Refresh cancelled."
                scan = inbox.scan()
                self._storage.submit(
                    lambda: self._cache().begin_scan(access.account)
                ).result()
                credential_warning = ""
                if access.remember and access.password:
                    try:
                        self._credentials.save(access.account, password)
                    except Exception:
                        credential_warning = (
                            " Could not save to Windows Credential Locker."
                        )
                progress(f"Downloading Inbox ({len(scan.uids)} messages)…")
                downloaded = 0
                for batch in inbox.batches(scan, self._cancelled):
                    self._storage.submit(
                        lambda: self._cache().commit_batch(scan.uid_validity, batch)
                    ).result()
                    downloaded += len(batch)
                    progress(f"Cached {downloaded} of {len(scan.uids)} Inbox messages…")
                if self._cancelled.is_set():
                    return "Refresh cancelled."
                self._storage.submit(
                    lambda: self._cache().finish_scan(scan.uid_validity)
                ).result()
            return (
                f"Inbox refreshed. {downloaded} current messages.{credential_warning}"
            )
        except RefreshError as error:
            return str(error)
        except ssl.SSLCertVerificationError:
            return "Could not verify Gmail’s TLS certificate."
        except sqlite3.Error:
            return "Could not write to the local Inbox cache."
        except (OSError, imaplib.IMAP4.abort):
            return "Could not reach Gmail or the connection was interrupted."
        except (imaplib.IMAP4.error, ValueError, LookupError):
            return "Gmail returned an unexpected Inbox response or message format."

    def cancel(self) -> None:
        self._cancelled.set()

    def close(self) -> None:
        self.cancel()
        self._smtp.shutdown(wait=True)
        self._network.shutdown(wait=True)
        self._storage.submit(self._close_cache).result()
        self._storage.shutdown(wait=True)

    def _close_cache(self) -> None:
        if self._repository is not None:
            self._repository.close()
