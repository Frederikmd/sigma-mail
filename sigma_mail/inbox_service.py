"""Coordinate Gmail and SQLite operations on their respective workers."""

import imaplib
import logging
import sqlite3
import ssl
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from email.utils import make_msgid
from functools import partial
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from .action_trace import ActionTrace, current_action, imap_call
from .gmail_imap import (
    Access,
    AppPasswordRequired,
    BulkSyncPaused,
    CredentialStore,
    GmailInbox,
    InboxScan,
    MailboxOutcomeUnknown,
    MailboxRejected,
    MailboxScanTimeout,
    MoveState,
    RefreshError,
)
from .gmail_smtp import (
    SMTPPreflightError,
    UNCERTAIN_MESSAGE,
    gmail_session,
    prepare_message,
    submit,
)
from .inbox_cache import (
    DraftConflict,
    InboxCache,
    InboxSnapshot,
    SubmissionBlocked,
    TemplateConflict,
    remote_folder_id,
)
from .models import (
    ContentResult,
    Draft,
    DraftSaved,
    FieldError,
    Folder,
    GmailReadState,
    MailTemplate,
    MessageSummary,
    SendResult,
)
from .models import StorageFailure, Submission
from .search_service import SearchService
from .search_worker import SearchOutcome
from .spam_filter import predict, SpamUnavailable
from .validation import has_header_controls, recipient_keys, validate_submission

MAILBOX_ERRORS = (
    RefreshError,
    OSError,
    sqlite3.Error,
    imaplib.IMAP4.error,
    ValueError,
    LookupError,
)
SENT_DOWNLOAD_LIMIT = 100
FOLDER_LIST_STEP = "listing Gmail folders"
CACHED_FLAGS_STEP = "checking cached message flags"
MAX_REFRESH_RECONNECTS = 3
IMAP_COOLDOWN_SECONDS = 300
logger = logging.getLogger(__name__)


class _RefreshConnectionLost(RefreshError):
    def __init__(self, step: str, error: Exception) -> None:
        self.step = step
        reason = (
            "Gmail timed out" if isinstance(error, TimeoutError)
            else "The Gmail connection was interrupted"
        )
        super().__init__(f"{reason} while {step}.")


class _DownloadPreempted(Exception):
    """Yield the IMAP worker after the last committed batch."""


@dataclass
class _ScanProgress:
    """Work committed for one folder and UIDVALIDITY on the refresh connection."""

    completed: set[int] = field(default_factory=set)
    downloaded: set[int] = field(default_factory=set)


def _log_worker_exception(operation: str, error: Exception) -> None:
    logger.error(
        "%s raised %s\n%s", operation, type(error).__name__,
        "".join(traceback.format_tb(error.__traceback__)),
    )


@contextmanager
def _refresh_network_step(step: str) -> Iterator[None]:
    try:
        yield
    except ssl.SSLCertVerificationError:
        raise
    except MailboxScanTimeout as error:
        raise _RefreshConnectionLost(error.step, error) from (error.__cause__ or error)
    except (OSError, imaplib.IMAP4.abort) as error:
        raise _RefreshConnectionLost(step, error) from error


@dataclass(frozen=True)
class MailboxResult:
    message: str
    online: bool
    refreshed: bool = False
    needs_app_password: bool = False
    action_confirmed: bool = False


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
        self._mailbox_actions = ThreadPoolExecutor(max_workers=1, thread_name_prefix="imap-actions")
        self._imap_lock = Lock()
        self._imap_cooldown_until: dict[str, float] = {}
        self._sync_active = False
        self._committed_bodies = 0
        self._priority_folder: str | None = None
        self._priority_message: tuple[str, int, int] | None = None
        self._smtp = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smtp")
        self._spam = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spam")
        self._storage = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        # Only the SQLite worker reads or changes these revisions.
        self._folder_revisions: dict[str, int] = {}
        self._read_revision = 0
        self._catalog_revision = 0
        self._account_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="account")
        self._search = SearchService(path)
        self._repository: InboxCache | None = None
        self._session_access = Access("")
        self._cancelled = Event()
        self._stop_spam = Event()

    def _cache(self) -> InboxCache:
        if self._repository is None:
            self._repository = InboxCache(self._path)
        return self._repository

    def snapshot(self) -> Future[InboxSnapshot]:
        return self._storage.submit(lambda: self._cache().snapshot())

    def prioritize_folder(self, folder_id: str) -> None:
        with self._imap_lock:
            if self._sync_active:
                self._priority_folder = folder_id
                self._priority_message = None

    def prioritize_message(self, message_id: str) -> None:
        folder_id = remote_folder_id(message_id)
        epoch, uid = map(int, message_id.rsplit(":", 2)[-2:])
        with self._imap_lock:
            if self._sync_active:
                self._priority_folder = folder_id
                self._priority_message = (folder_id, epoch, uid)

    def clear_message_priority(self) -> None:
        with self._imap_lock:
            self._priority_message = None

    def _folder_revision(self, folder_id: str) -> tuple[int, int]:
        return (self._folder_revisions.get(folder_id, 0), self._read_revision)

    def _invalidate_folders(self, *folder_ids: str) -> None:
        for folder_id in folder_ids:
            self._folder_revisions[folder_id] = self._folder_revisions.get(folder_id, 0) + 1

    def _apply_scan_update(
        self, folder_id: str, revision: tuple[int, int], update: Callable[[], None]
    ) -> None:
        # Compare and commit on the same worker as the verified mailbox action.
        if revision != self._folder_revision(folder_id):
            raise _DownloadPreempted()
        update()

    def _save_action_folders(self, folders: tuple[Folder, ...]) -> None:
        self._invalidate_catalog()
        self._cache().save_folders(folders)

    def _invalidate_catalog(self) -> None:
        self._catalog_revision += 1

    def _invalidate_read_states(self) -> None:
        self._read_revision += 1

    @staticmethod
    def _run_traced(trace: ActionTrace | None, action: Callable, *args):
        token = current_action.set(trace)
        try:
            if trace is not None:
                trace.mark("worker_start")
            return action(*args)
        finally:
            current_action.reset(token)

    def _action_cache_call(self, stage: str, action: Callable):
        trace = current_action.get()
        if trace is None:
            return self._storage.submit(action).result()

        def run():
            trace.mark(f"{stage}_start")
            try:
                return action()
            finally:
                trace.mark(f"{stage}_end")

        trace.mark(f"{stage}_submitted")
        return self._storage.submit(run).result()

    def whitelist(self) -> Future[tuple[str, ...]]:
        return self._storage.submit(lambda: self._cache().whitelist())

    def change_whitelist(self, address: str, add: bool) -> Future[tuple[str, ...]]:
        def change() -> tuple[str, ...]:
            cache = self._cache()
            cache.change_whitelist(address, add)
            return cache.whitelist()

        return self._storage.submit(change)

    def correct_spam(self, message: MessageSummary, spam: bool):
        return self._storage.submit(
            lambda: self._cache().store_classification(
                message.gmail_message_id or message.id, spam, "manual"
            )
        )

    def classify_spam(self, progress: Callable[[str], None]) -> Future[str]:
        return self._spam.submit(self._classify, progress)

    def _classify(self, progress: Callable[[str], None]) -> str:
        try:
            candidates = self._storage.submit(
                lambda: self._cache().classify_candidates()
            ).result()
            if not candidates:
                return ""
            progress("Classifying downloaded mail locally…")
            for offset in range(0, len(candidates), 16):
                if self._stop_spam.is_set():
                    return ""
                batch = candidates[offset : offset + 16]
                labels = predict([body for _, body, _ in batch], cancel=self._stop_spam)
                if self._stop_spam.is_set():
                    return ""
                results = [
                    (identity, sender, label)
                    for (identity, _, sender), label in zip(batch, labels)
                    if label is not None
                ]
                self._storage.submit(self._save_model_results, results).result()
                checked = offset + len(batch)
                progress(f"Checked {checked} of {len(candidates)} messages for spam…")
        except SpamUnavailable as error:
            return str(error)
        except (OSError, sqlite3.Error) as error:
            _log_worker_exception("Spam classification", error)
            return "Spam classification could not be saved."
        except Exception as error:
            _log_worker_exception("Spam classification", error)
            raise
        return ""

    def _save_model_results(self, results: list[tuple[str, str, bool]]) -> None:
        self._cache().save_model_results(results)

    def search(self, query: str, advanced: bool) -> Future[SearchOutcome]:
        return self._search.start(query, advanced)

    def cancel_search(self) -> None:
        self._search.cancel()

    def list_templates(self) -> Future[tuple[MailTemplate, ...] | StorageFailure]:
        def read() -> tuple[MailTemplate, ...] | StorageFailure:
            try:
                return self._cache().list_templates()
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("Could not load templates from local storage.")

        return self._storage.submit(read)

    def save_template(
        self, template: MailTemplate, addresses: str, *, create: bool
    ) -> Future[MailTemplate | StorageFailure]:
        def save() -> MailTemplate | StorageFailure:
            name = template.name.strip()
            if not name or has_header_controls(name):
                return StorageFailure("Enter a template name on one line.")
            if has_header_controls(template.subject):
                return StorageFailure("Enter a subject on one line.")
            try:
                recipients = tuple(dict.fromkeys(recipient_keys(addresses)))
            except ValueError as error:
                return StorageFailure(f"Check the recipient addresses. {error}")
            clean = replace(template, name=name, recipients=recipients)
            try:
                self._cache().save_template(clean, create=create)
            except TemplateConflict as error:
                return StorageFailure(str(error))
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("Could not save the template to local storage.")
            return clean

        return self._storage.submit(save)

    def delete_template(self, template_id: str) -> Future[StorageFailure | None]:
        def delete() -> StorageFailure | None:
            try:
                self._cache().delete_template(template_id)
            except (OSError, sqlite3.Error):
                return StorageFailure(
                    "Could not delete the template from local storage."
                )
            return None

        return self._storage.submit(delete)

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

    def delete_draft(self, draft: Draft) -> Future[StorageFailure | None]:
        def delete() -> StorageFailure | None:
            try:
                self._cache().delete_draft(draft)
            except DraftConflict as error:
                return StorageFailure(str(error))
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("Could not delete the draft from local storage.")
            return None

        return self._storage.submit(delete)

    def send_draft(
        self, draft: Draft, previous: Draft | None, *, trace: ActionTrace | None = None,
        on_sent_reconciled: Callable[[], None] | None = None,
    ) -> Future[SendResult | FieldError]:
        if trace is not None:
            trace.mark("action_submitted")
        return self._smtp.submit(self._run_traced, trace, self._send_draft, draft, previous, on_sent_reconciled)

    def _send_draft(
        self, draft: Draft, previous: Draft | None, on_sent_reconciled: Callable[[], None] | None,
    ) -> SendResult | FieldError:
        recipients = validate_submission(draft)
        if isinstance(recipients, FieldError):
            return recipients
        saved = None
        attempt_id = str(uuid4())
        try:
            if self._cancelled.is_set():
                return SendResult(error="Reconnect to Gmail before sending.")
            account = self._action_cache_call("profile_read", lambda: self._cache().account)
            if not account:
                return SendResult(
                    error="Connect to Gmail from the mailbox before sending."
                )
            draft = replace(draft, sender=account)
            self._action_cache_call("draft_write", lambda: self._cache().save_for_send(draft, previous))
            saved = draft
            message_id = make_msgid(domain=account.rsplit("@", 1)[-1])
            addresses, data = prepare_message(
                account, draft, recipients, message_id=message_id
            )
            try:
                password = self._password_for(Access(account))
            except RefreshError as error:
                return SendResult(error=str(error), saved_draft=saved)
            if not password:
                return SendResult(
                    error="Select Connect to Gmail and enter an app password.",
                    saved_draft=saved,
                )
            if self._cancelled.is_set():
                return SendResult(error="Disconnected from Gmail.", saved_draft=saved)
            with gmail_session(account, password) as session:
                if self._cancelled.is_set():
                    return SendResult(error="Disconnected from Gmail.", saved_draft=saved)
                self._action_cache_call(
                    "pending_write", lambda: self._cache().begin_submission(
                        attempt_id, draft, message_id
                    )
                )
                try:
                    if self._cancelled.is_set():
                        outcome = Submission("failed", "Disconnected before submission.")
                    else:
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
            self._action_cache_call("cache_write", lambda: self._cache().record_submission(attempt_id, outcome))
        except (sqlite3.Error, OSError):
            return SendResult(
                submission=outcome,
                error="Could not record the outcome locally. Check Gmail Sent before sending again.",
                saved_draft=saved,
                blocked=True,
            )
        sent_status = ""
        if outcome.state == "accepted":
            trace = current_action.get()
            if trace is not None:
                trace.mark("sent_readback_queued")
            self._network.submit(
                self._reconcile_after_send, account, password, attempt_id, message_id,
                trace, on_sent_reconciled,
            )
            sent_status = "Gmail Sent confirmation pending."
        return SendResult(
            submission=outcome,
            sent_status=sent_status,
            saved_draft=saved,
            blocked=outcome.state != "failed",
        )

    def _reconcile_after_send(
        self, account: str, password: str, attempt_id: str, message_id: str,
        trace: ActionTrace | None, on_sent_reconciled: Callable[[], None] | None,
    ) -> None:
        if self._cancelled.is_set():
            return
        token = current_action.set(trace)
        try:
            pending = self._storage.submit(lambda: self._cache().unreconciled_sent()).result()
            if (attempt_id, message_id) not in pending:
                return
            if trace is not None:
                trace.mark("sent_readback_start")
            with self._mailbox_session(Access(account, password), background=True) as inbox:
                confirmed = self._reconcile_sent(
                    inbox, inbox.list_folders(), ((attempt_id, message_id),)
                )
            if confirmed and on_sent_reconciled is not None:
                on_sent_reconciled()
        except MAILBOX_ERRORS:
            # SMTP acceptance has already been saved. Refresh can retry readback.
            return

        finally:
            if trace is not None:
                trace.mark("sent_readback_end")
            current_action.reset(token)

    def _reconcile_sent(
        self,
        inbox: GmailInbox,
        folders: tuple[Folder, ...],
        attempts: tuple[tuple[str, str], ...],
    ) -> int:
        sent = [folder for folder in folders if folder.role == "sent"]
        if len(sent) != 1:
            return 0
        confirmed = 0
        for attempt_id, message_id in attempts:
            provider_id = inbox.find_sent(sent[0].id, message_id)
            if provider_id is not None:
                self._action_cache_call("sent_cache_write", lambda: self._confirm_sent(attempt_id, provider_id))
                confirmed += 1
        return confirmed

    def _confirm_sent(self, attempt_id: str, provider_id: str) -> None:
        self._cache().confirm_sent(attempt_id, provider_id)

    def read_body(self, message_id: str) -> Future[ContentResult]:
        def read() -> ContentResult:
            try:
                return self._cache().read_body(message_id)
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure(
                    "Could not read the message from the local cache."
                )

        return self._storage.submit(read)

    def refresh(
        self,
        access: Access,
        progress: Callable[[str], None],
        folder_id: str = "inbox",
        *,
        include_sent: bool = False,
        include_custom_folders: bool = False,
        on_authenticated: Callable[[], None] | None = None,
        on_cache_updated: Callable[[], None] | None = None,
        on_reconnecting: Callable[[], None] | None = None,
        on_folders_ready: Callable[[], None] | None = None,
    ) -> Future[MailboxResult]:
        self._cancelled.clear()

        def run() -> MailboxResult:
            started = monotonic()
            self._committed_bodies = 0
            logger.info("Gmail sync started.")
            with self._imap_lock:
                self._sync_active = True
            try:
                result = self._refresh(
                    access, progress, folder_id,
                    include_sent=include_sent, include_custom_folders=include_custom_folders,
                    on_authenticated=on_authenticated, on_cache_updated=on_cache_updated,
                    on_reconnecting=on_reconnecting, on_folders_ready=on_folders_ready,
                )
                logger.info(
                    "Gmail sync finished (online=%s, refreshed=%s, elapsed=%.2fs).",
                    result.online, result.refreshed, monotonic() - started,
                )
                return result
            except Exception as error:
                _log_worker_exception("Gmail sync", error)
                raise
            finally:
                with self._imap_lock:
                    self._sync_active = False
                    self._priority_folder = None
                    self._priority_message = None

        return self._network.submit(run)

    def _password_for(self, access: Access) -> str:
        if access.password:
            return access.password
        session_access = self._session_access
        if session_access.account == access.account:
            return session_access.password
        try:
            return self._credentials.read(access.account)
        except Exception:
            raise AppPasswordRequired(
                "Could not open Windows Credential Locker. Enter an app password."
            ) from None

    def _profile_password(self, access: Access) -> str:
        self._check_connected_work()
        account = self._action_cache_call("profile_read", lambda: self._cache().account)
        if account and account != access.account:
            raise RefreshError("This cache belongs to a different Gmail account.")
        password = self._password_for(access)
        if not password:
            raise AppPasswordRequired("Enter a Gmail app password to connect.")
        self._check_connected_work()
        return password

    def _check_connected_work(self) -> None:
        if self._cancelled.is_set():
            raise RefreshError("Gmail operation stopped.")

    def _authenticate(self, inbox: GmailInbox, account: str, password: str) -> None:
        self._check_connected_work()
        try:
            inbox.authenticate(account, password)
        except RefreshError:
            self._session_access = Access("")
            raise
        self._check_connected_work()
        self._session_access = Access(account, password)

    def _note_imap_throttle(self, account: str) -> None:
        with self._imap_lock:
            now = monotonic()
            already_paused = self._imap_cooldown_until.get(account, 0) > now
            self._imap_cooldown_until[account] = now + IMAP_COOLDOWN_SECONDS
        if not already_paused:
            logger.info("Gmail reported IMAP throttling. Background sync paused.")

    def _check_imap_cooldown(self, account: str) -> None:
        with self._imap_lock:
            seconds = self._imap_cooldown_until.get(account, 0) - monotonic()
        if seconds > 0:
            minutes = int((seconds + 59) // 60) or 1
            unit = "minute" if minutes == 1 else "minutes"
            raise BulkSyncPaused(
                f"Gmail is limiting IMAP requests. Background sync paused. "
                f"Cached mail is available. Try Refresh in about {minutes} {unit}."
            )

    def _watch_imap_throttle(self, inbox: GmailInbox, account: str, *, background: bool) -> None:
        if isinstance(inbox, GmailInbox):
            inbox.configure_throttle(
                lambda: self._note_imap_throttle(account),
                (lambda: self._check_imap_cooldown(account)) if background else None,
            )

    @contextmanager
    def _mailbox_session(self, access: Access, *, background: bool = False) -> Iterator[GmailInbox]:
        if background:
            self._check_imap_cooldown(access.account)
        password = self._profile_password(access)
        with ExitStack() as stack:
            connection = imap_call("IMAP connect", stack.enter_context, self._connect())
            self._watch_imap_throttle(connection, access.account, background=background)
            self._check_connected_work()
            imap_call("LOGIN", connection.authenticate, access.account, password)
            self._check_connected_work()
            yield connection

    def _download(
        self,
        inbox: GmailInbox,
        account: str,
        folder: Folder,
        progress: Callable[[str], None],
        on_cache_updated: Callable[[], None] | None = None,
        *,
        revision: tuple[int, int],
        scans: dict[tuple[str, int], _ScanProgress],
        should_yield: Callable[[InboxScan, set[int]], bool] | None = None,
        preview: bool = False,
        check_cached_flags: bool = True,
    ) -> tuple[int, int]:
        if self._cancelled.is_set():
            raise RefreshError("Refresh cancelled.")

        def save(update: Callable[[], None]) -> None:
            self._storage.submit(self._apply_scan_update, folder.id, revision, update).result()

        published_recent_mail = False

        def cache_recent(recent: InboxScan) -> None:
            nonlocal published_recent_mail
            self._check_connected_work()
            if should_yield is not None and should_yield(recent, set()):
                raise _DownloadPreempted()
            cached = self._storage.submit(
                lambda: self._cache().reusable_uids(folder.id, recent.uid_validity)
            ).result()
            saved = scans.setdefault((folder.id, recent.uid_validity), _ScanProgress())
            missing = tuple(
                uid for uid in recent.uids if uid not in cached and uid not in saved.completed
            )
            if missing:
                progress(f"Downloading recent mail in {folder.name}…")
                with _refresh_network_step("downloading recent message bodies"):
                    batches = list(inbox.batches(replace(recent, uids=missing), self._cancelled))
                for batch in batches:
                    save(
                        lambda: self._cache().commit_batch(
                            recent.uid_validity, batch, folder.id, track_scan=False,
                        )
                    )
                    self._committed_bodies += len(batch)
                    published_recent_mail = True
                    saved.completed.update(uid for uid, _ in batch)
                    saved.downloaded.update(uid for uid, _ in batch)
                    if on_cache_updated is not None:
                        on_cache_updated()
            if should_yield is not None and should_yield(recent, set()):
                raise _DownloadPreempted()
            self._check_connected_work()
            progress(f"Listing all messages in {folder.name}…")

        progress(f"Opening {folder.name}…")
        with _refresh_network_step("listing messages"):
            scan = (
                inbox.scan(folder.id, on_recent=cache_recent)
                if preview else inbox.scan(folder.id)
            )
        self._check_connected_work()
        observed_uids = None
        if folder.role == "sent":
            observed_uids = scan.uids
            scan = replace(scan, uids=scan.uids[:SENT_DOWNLOAD_LIMIT])
        saved = scans.setdefault((folder.id, scan.uid_validity), _ScanProgress())
        save(lambda: self._cache().begin_scan(account))
        cached = self._storage.submit(
            lambda: self._cache().reusable_uids(folder.id, scan.uid_validity)
        ).result()
        # A fresh listing revalidates membership. Already committed checks
        # for the same folder and UIDVALIDITY need no second flag fetch.
        resumed = tuple(uid for uid in scan.uids if uid in saved.completed)
        if resumed:
            save(
                lambda: self._cache().record_listed_messages(
                    folder.id, scan.uid_validity, resumed
                )
            )
        reusable = tuple(uid for uid in scan.uids if uid in cached and uid not in saved.completed)
        reused = set(resumed)
        if reusable and not check_cached_flags:
            save(
                lambda: self._cache().record_listed_messages(
                    folder.id, scan.uid_validity, reusable
                )
            )
            saved.completed.update(reusable)
            reused.update(reusable)
        elif reusable:
            if should_yield is not None and should_yield(scan, set()):
                raise _DownloadPreempted()
            progress(f"Checking read status in {folder.name}…")
            with _refresh_network_step(CACHED_FLAGS_STEP):
                unread = set(inbox.unread_uids(self._cancelled))
            self._check_connected_work()
            # The complete UID list and matching UIDVALIDITY already identify
            # the cached messages. Only their read status needs refreshing.
            states = {uid: GmailReadState(cached[uid], uid not in unread) for uid in reusable}
            save(
                lambda: self._cache().record_reused_messages(
                    folder.id, scan.uid_validity, states
                )
            )
            saved.completed.update(reusable)
            reused.update(reusable)
        if reused and on_cache_updated is not None:
            on_cache_updated()

        missing = tuple(uid for uid in scan.uids if uid not in reused)
        pending = set(missing)
        if should_yield is not None:
            with self._imap_lock:
                if self._priority_message is not None:
                    source, epoch, uid = self._priority_message
                    if source == folder.id:
                        self._priority_message = None
                        if epoch == scan.uid_validity and uid in pending:
                            missing = (uid, *(item for item in missing if item != uid))
            if should_yield(scan, pending):
                raise _DownloadPreempted()

        # A recent body batch already gives the UI mail to display while the
        # remaining bodies download. Skip the second, header-only preview.
        if preview and missing and not published_recent_mail:
            try:
                with _refresh_network_step("downloading message headers"):
                    headers = inbox.preview_headers(scan, missing)
            except (_RefreshConnectionLost, BulkSyncPaused):
                raise
            except RefreshError:
                logger.warning("Gmail header preview unavailable. Continuing with message bodies.")
                headers = []
            if headers:
                save(
                    lambda: self._cache().commit_batch(
                        scan.uid_validity, headers, folder.id, preview=True,
                    )
                )
                if on_cache_updated is not None:
                    on_cache_updated()
        total = len(missing)
        logger.info(
            "Mailbox scan ready (role=%s, listed=%d, reused=%d, resumed=%d, pending=%d).",
            folder.role, len(scan.uids), len(reused), len(resumed), total,
        )
        if total:
            noun = "message" if total == 1 else "messages"
            progress(f"Downloading {total} {noun} in {folder.name} · {len(reused)} already cached…")
        downloaded = 0
        next_checkpoint = 1
        batches = iter(inbox.batches(replace(scan, uids=missing), self._cancelled))
        while True:
            if pending and should_yield is not None and should_yield(scan, pending):
                raise _DownloadPreempted()
            with _refresh_network_step("downloading message bodies"):
                batch = next(batches, None)
            if batch is None:
                break
            batch_uids = {uid for uid, _ in batch}
            if len(batch_uids) != len(batch) or not batch_uids.issubset(pending):
                raise RefreshError(f"Gmail returned unexpected message identifiers in {folder.name}.")
            save(lambda: self._cache().commit_batch(scan.uid_validity, batch, folder.id))
            self._committed_bodies += len(batch)
            saved.completed.update(batch_uids)
            saved.downloaded.update(batch_uids)
            pending.difference_update(batch_uids)
            downloaded += len(batch)
            if downloaded >= next_checkpoint or (batch and not pending):
                logger.info("Mailbox bodies committed (role=%s, downloaded=%d/%d).",
                            folder.role, downloaded, total)
                next_checkpoint = downloaded + 256
            if batch and on_cache_updated is not None:
                on_cache_updated()
            if total:
                progress(f"Downloaded {downloaded} of {total} messages in {folder.name}…")
        if self._cancelled.is_set():
            raise RefreshError("Refresh cancelled.")
        if pending:
            raise RefreshError(f"Gmail did not return every message in {folder.name}.")
        save(
            lambda: self._cache().finish_scan(
                scan.uid_validity, folder.id, observed_uids=observed_uids
            )
        )
        return len(scan.uids), len(saved.downloaded.intersection(scan.uids))

    def _refresh(
        self,
        access: Access,
        progress: Callable[[str], None],
        folder_id: str,
        *,
        include_sent: bool,
        include_custom_folders: bool,
        on_authenticated: Callable[[], None] | None,
        on_cache_updated: Callable[[], None] | None,
        on_reconnecting: Callable[[], None] | None,
        on_folders_ready: Callable[[], None] | None,
    ) -> MailboxResult:
        reconnects = 0
        bodies_at_last_reconnect = self._committed_bodies
        inbox_only = False
        check_cached_flags = True
        while True:
            try:
                return self._refresh_once(
                    access, progress, folder_id,
                    include_sent=include_sent, include_custom_folders=include_custom_folders,
                    on_authenticated=on_authenticated, on_cache_updated=on_cache_updated,
                    on_folders_ready=on_folders_ready, inbox_only=inbox_only,
                    preview=not reconnects, check_cached_flags=check_cached_flags,
                )
            except _RefreshConnectionLost as error:
                if self._cancelled.is_set():
                    return MailboxResult("Refresh cancelled.", online=False)
                try:
                    self._check_imap_cooldown(access.account)
                except BulkSyncPaused as paused:
                    return MailboxResult(str(paused), online=self._session_access.account == access.account)
                logger.warning(
                    "Gmail refresh interrupted while %s (%s).",
                    error.step, type(error.__cause__).__name__,
                )
                can_skip_failed_step = (error.step == FOLDER_LIST_STEP and not inbox_only) or (
                    error.step == CACHED_FLAGS_STEP and check_cached_flags
                )
                if reconnects >= MAX_REFRESH_RECONNECTS or (
                    reconnects and self._committed_bodies == bodies_at_last_reconnect
                    and not can_skip_failed_step
                ):
                    return MailboxResult(
                        f"Refresh failed. {error} Mail already saved is available offline.",
                        online=False,
                    )
                reconnects += 1
                bodies_at_last_reconnect = self._committed_bodies
                if on_reconnecting is not None:
                    on_reconnecting()
                if error.step == FOLDER_LIST_STEP:
                    inbox_only = True
                    progress("Gmail folder list unavailable. Reconnecting to sync Inbox…")
                elif error.step == CACHED_FLAGS_STEP:
                    check_cached_flags = False
                    progress("Gmail read-state check interrupted. Reconnecting to download mail…")
                else:
                    progress(f"{error} Reconnecting to resume sync…")

    def _refresh_once(
        self,
        access: Access,
        progress: Callable[[str], None],
        folder_id: str,
        *,
        include_sent: bool,
        include_custom_folders: bool,
        on_authenticated: Callable[[], None] | None,
        on_cache_updated: Callable[[], None] | None,
        on_folders_ready: Callable[[], None] | None,
        inbox_only: bool,
        preview: bool,
        check_cached_flags: bool,
    ) -> MailboxResult:
        try:
            self._check_imap_cooldown(access.account)
            password = self._profile_password(access)
            if self._cancelled.is_set():
                return MailboxResult("Refresh cancelled.", online=False)
            with ExitStack() as connection:
                with _refresh_network_step("connecting to Gmail IMAP"):
                    inbox = connection.enter_context(self._connect())
                self._watch_imap_throttle(inbox, access.account, background=True)
                with _refresh_network_step("signing in"):
                    self._authenticate(inbox, access.account, password)
                self._storage.submit(lambda: self._cache().begin_scan(access.account)).result()
                credential_warning = ""
                if access.remember and access.password:
                    try:
                        self._credentials.save(access.account, password)
                    except Exception:
                        credential_warning = " Could not save to Windows Credential Locker."
                if on_authenticated is not None:
                    on_authenticated()
                catalog_revision = self._storage.submit(lambda: self._catalog_revision).result()
                discovered = ()
                if not inbox_only:
                    with _refresh_network_step(FOLDER_LIST_STEP):
                        discovered = inbox.list_folders()
                self._check_connected_work()
                def save_catalog() -> tuple[Folder, ...]:
                    cache = self._cache()
                    if inbox_only:
                        return ()
                    if catalog_revision == self._catalog_revision:
                        cache.save_folders(discovered)
                        return discovered
                    return tuple(folder for folder in cache.snapshot().folders if folder.provider_present)

                folders = self._storage.submit(save_catalog).result()
                available = {folder.id: folder for folder in folders}
                available["inbox"] = Folder("inbox", "Inbox")
                folder = available.get(folder_id, available["inbox"])
                if on_folders_ready is not None:
                    on_folders_ready()

                junk = (
                    [item for item in folders if item.role == "junk"]
                    if not inbox_only and folder.id == "inbox" else None
                )
                sent = (
                    [item for item in folders if item.role == "sent"]
                    if not inbox_only and (folder.id == "inbox" or include_sent) and folder.role != "sent"
                    else None
                )
                custom = tuple(
                    item for item in folders if item.role == "mail" and item.id != folder.id
                ) if include_custom_folders else ()
                required = [folder]
                for source in (junk, sent):
                    if source is not None and len(source) == 1:
                        required.append(source[0])
                results, failures = self._sync_folders(
                    inbox, access.account, available, tuple(required), custom, progress,
                    on_cache_updated, interactive=preview and on_folders_ready is not None,
                    check_cached_flags=check_cached_flags,
                )
                current, downloaded = results[folder.id]
                noun = "message" if current == 1 else "messages"
                refresh_status = (
                    f"{folder.name} refreshed. {current} current {noun}."
                )
                if current != downloaded:
                    refresh_status += f" {current - downloaded} from cache."
                for source, name in ((junk, "Spam"), (sent, "Sent")):
                    if source is None:
                        continue
                    if len(source) != 1:
                        refresh_status += f" Gmail did not identify a single {name} mailbox."
                        continue
                    current, downloaded = results[source[0].id]
                    noun = "message" if downloaded == 1 else "messages"
                    refresh_status += f" Downloaded {downloaded} {noun} from Gmail {name}."
                    if current != downloaded:
                        refresh_status += f" {current - downloaded} from the Gmail {name} cache."
                if custom:
                    synced = sum(item.id in results for item in custom)
                    refresh_status += f" Synced {synced} of {len(custom)} custom Gmail folders."
                if failures:
                    names = ", ".join(f"“{available[item].name}”" for item in failures)
                    refresh_status += f" Could not sync {names}."
                self._check_connected_work()
                self._check_imap_cooldown(access.account)
            if inbox_only:
                refresh_status += " Gmail’s folder list was unavailable. Refresh to try it again."
            elif folder.id != folder_id:
                refresh_status = f"Selected folder is no longer listed by Gmail. {refresh_status}"
            if not check_cached_flags:
                refresh_status += " Cached read status may be out of date. Refresh to check it again."
            return MailboxResult(
                f"{refresh_status}{credential_warning}",
                online=True,
                refreshed=True,
            )
        except BulkSyncPaused as paused:
            return MailboxResult(str(paused), online=self._session_access.account == access.account)
        except _RefreshConnectionLost:
            raise
        except MAILBOX_ERRORS as error:
            try:
                self._check_imap_cooldown(access.account)
            except BulkSyncPaused as paused:
                return MailboxResult(str(paused), online=self._session_access.account == access.account)
            if not isinstance(error, RefreshError):
                _log_worker_exception("Gmail sync attempt", error)
            return self._mailbox_error(error)

    def _sync_folders(
        self,
        inbox: GmailInbox,
        account: str,
        available: dict[str, Folder],
        required: tuple[Folder, ...],
        custom: tuple[Folder, ...],
        progress: Callable[[str], None],
        on_cache_updated: Callable[[], None] | None,
        *,
        interactive: bool,
        check_cached_flags: bool,
    ) -> tuple[dict[str, tuple[int, int]], set[str]]:
        pending = {item.id: item for item in (*required, *custom)}
        required_ids = {item.id for item in required}
        results = {}
        failures = set()
        previewed = set()
        scans: dict[tuple[str, int], _ScanProgress] = {}

        def needs_sync(folder_id: str | None) -> bool:
            return folder_id in available and folder_id not in results and folder_id not in failures

        def should_yield(scan: InboxScan, uids: set[int]) -> bool:
            with self._imap_lock:
                selected = self._priority_folder
                mail = self._priority_message
                return (
                    (selected != scan.folder_id and needs_sync(selected))
                    or (mail is not None and mail[:2] == (scan.folder_id, scan.uid_validity) and mail[2] in uids)
                )

        while True:
            self._check_connected_work()
            with self._imap_lock:
                selected = self._priority_folder
                self._priority_folder = None
            if selected is not None and needs_sync(selected):
                pending.setdefault(selected, available[selected])
                folder_id = selected
            elif pending:
                folder_id = next(iter(pending))
            else:
                return results, failures
            folder = pending[folder_id]
            preview = (
                interactive and folder_id not in previewed
                and (folder_id == required[0].id or folder_id == selected)
            )
            if preview:
                previewed.add(folder_id)
            revision = self._storage.submit(self._folder_revision, folder_id).result()
            try:
                results[folder_id] = self._download(
                    inbox, account, folder, progress, on_cache_updated,
                    revision=revision, scans=scans, should_yield=should_yield,
                    preview=preview, check_cached_flags=check_cached_flags,
                )
            except _DownloadPreempted:
                # The next scan lists current UIDs and continues the saved work.
                continue
            except (_RefreshConnectionLost, BulkSyncPaused):
                raise
            except RefreshError:
                self._check_connected_work()
                # A concurrent action can remove a UID before the fetch returns.
                self._mailbox_actions.submit(lambda: None).result()
                self._check_connected_work()
                if revision != self._storage.submit(self._folder_revision, folder_id).result():
                    continue
                if folder_id in required_ids:
                    raise
                failures.add(folder_id)
            del pending[folder_id]

    def create_folder(
        self, account: str, name: str, *, trace: ActionTrace | None = None,
    ) -> Future[MailboxResult]:
        if trace is not None:
            trace.mark("action_submitted")
        return self._mailbox_actions.submit(self._run_traced, trace, self._create_folder, Access(account), name)

    def _create_folder(self, access: Access, name: str) -> MailboxResult:
        try:
            with self._mailbox_session(access) as inbox:
                folders = inbox.create_folder(name)
        except MAILBOX_ERRORS as error:
            if isinstance(error, MailboxOutcomeUnknown):
                self._storage.submit(self._invalidate_catalog).result()
            return self._mailbox_error(error, action="Folder creation")
        try:
            self._action_cache_call("cache_write", lambda: self._save_action_folders(folders))
        except (OSError, sqlite3.Error):
            return MailboxResult(
                "Gmail confirmed the folder. The local cache could not update. Refresh to see it.",
                online=False,
            )
        return MailboxResult(f"Created Gmail folder “{name}”.", online=True, action_confirmed=True)

    def move_messages(
        self,
        account: str,
        source: Folder,
        destination: Folder | None,
        messages: tuple[MessageSummary, ...],
    ) -> Future[MailboxResult]:
        return self.move_selection(account, ((source, messages),), destination)

    def move_selection(
        self,
        account: str,
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        destination: Folder | None,
        *, trace: ActionTrace | None = None,
    ) -> Future[MailboxResult]:
        access = Access(account)
        action = partial(self._move_messages, access, destination=destination)
        queued_at = monotonic()

        def move() -> MailboxResult:
            logger.info("Gmail move started (wait=%.2fs).", monotonic() - queued_at)
            return self._mutate_sources(selection, action)

        if trace is not None:
            trace.mark("action_submitted")
        return self._mailbox_actions.submit(self._run_traced, trace, move)

    @staticmethod
    def _mutate_sources(
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        action: Callable[..., MailboxResult],
    ) -> MailboxResult:
        notes = []
        confirmed = True
        for index, (source, messages) in enumerate(selection):
            result = action(source=source, messages=messages)
            notes.append(result.message)
            confirmed = confirmed and result.action_confirmed
            if not result.online:
                if index + 1 < len(selection):
                    notes.append(
                        "Messages from other source mailboxes were not changed."
                    )
                return MailboxResult("\n".join(notes), online=False)
        return MailboxResult("\n".join(notes), online=True, action_confirmed=confirmed)

    def trash_messages(
        self,
        account: str,
        source: Folder,
        messages: tuple[MessageSummary, ...],
    ) -> Future[MailboxResult]:
        return self.move_messages(account, source, None, messages)

    @staticmethod
    def _selected_uids(
        source: Folder, messages: tuple[MessageSummary, ...]
    ) -> tuple[int, dict[int, str]]:
        subjects = {}
        epochs = set()
        for message in messages:
            parts = message.id.rsplit(":", 2)
            folder_id = remote_folder_id(message.id)
            if folder_id != source.id:
                raise RefreshError("The selection changed. Select the messages again.")
            epoch, uid = map(int, parts[-2:])
            if uid <= 0:
                raise RefreshError("The selection has an invalid message identifier.")
            epochs.add(epoch)
            subjects[uid] = message.subject or "(No subject)"
        if len(epochs) != 1:
            raise RefreshError("The selection is out of date. Refresh first.")
        return epochs.pop(), subjects

    def set_read(
        self,
        account: str,
        source: Folder,
        messages: tuple[MessageSummary, ...],
        is_read: bool,
    ) -> Future[MailboxResult]:
        return self.set_read_selection(account, ((source, messages),), is_read)

    def set_read_selection(
        self,
        account: str,
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        is_read: bool,
        *, trace: ActionTrace | None = None,
    ) -> Future[MailboxResult]:
        action = partial(self._set_read, Access(account), is_read=is_read)
        if trace is not None:
            trace.mark("action_submitted")
        return self._mailbox_actions.submit(self._run_traced, trace, self._mutate_sources, selection, action)

    @staticmethod
    def _cached_read_states(messages: tuple[MessageSummary, ...]) -> dict[int, GmailReadState]:
        return {
            int(message.id.rsplit(":", 1)[1]): GmailReadState(message.gmail_message_id, message.is_read)
            for message in messages if message.gmail_message_id
        }

    def _set_read(
        self,
        access: Access,
        source: Folder,
        messages: tuple[MessageSummary, ...],
        is_read: bool,
    ) -> MailboxResult:
        desired = "read" if is_read else "unread"
        try:
            epoch, subjects = self._selected_uids(source, messages)
            with self._mailbox_session(access) as inbox:
                observed = inbox.set_read(
                    source.id, epoch, tuple(subjects), is_read,
                    known_states=self._cached_read_states(messages),
                )
        except MAILBOX_ERRORS as error:
            if isinstance(error, MailboxOutcomeUnknown):
                self._storage.submit(self._invalidate_read_states).result()
            return self._mailbox_error(error, action=f"Mark as {desired}")

        confirmed = sum(state.is_read == is_read for state in observed.values())
        total = len(subjects)
        if confirmed == total:
            noun = "message" if total == 1 else "messages"
            result = f"Gmail confirms {total} {noun} marked as {desired}."
        else:
            details = []
            for uid, subject in subjects.items():
                state = observed.get(uid)
                status = "unknown"
                if state is not None:
                    status = "read" if state.is_read else "unread"
                details.append(f"“{subject}” (UID {uid}): {status}.")
            result = (
                f"Gmail confirms {confirmed} of {total} messages marked as {desired}. "
                "Refresh the folder and check Gmail before trying again.\n"
                + "\n".join(details)
            )
        def save() -> None:
            # Gmail's read flag applies across copies in different labels.
            self._invalidate_read_states()
            self._cache().save_read_states(source.id, epoch, observed)

        try:
            self._action_cache_call("cache_write", save)
        except (OSError, sqlite3.Error):
            return MailboxResult(
                f"{result} The local cache could not update. Refresh the folder.",
                online=False,
            )
        return MailboxResult(result, online=len(observed) == total, action_confirmed=confirmed == total)

    def _move_messages(
        self,
        access: Access,
        source: Folder,
        destination: Folder | None,
        messages: tuple[MessageSummary, ...],
    ) -> MailboxResult:
        result = ""
        action = "Move to Trash" if destination is None else "Move"
        folders = None
        try:
            epoch, subjects = self._selected_uids(source, messages)
            if destination is None:
                destination = self._action_cache_call("trash_lookup", lambda: self._cache().trash_folder())
            with self._mailbox_session(access) as inbox:
                if destination is None:
                    folders = inbox.list_folders()
                    trash_folders = [
                        folder for folder in folders if folder.role == "trash"
                    ]
                    if len(trash_folders) != 1:
                        raise MailboxRejected(
                            "Gmail did not identify a single Trash folder."
                        )
                    destination = trash_folders[0]
                self._check_connected_work()
                started = monotonic()
                logger.info("%s verifying in Gmail on the mailbox action connection.", action)
                verified = inbox.move(
                    source.id, destination.id, epoch, tuple(subjects),
                    known_states=self._cached_read_states(messages),
                )
            observed = verified.states
            moved_uids = tuple(uid for uid, state in observed.items() if state == "moved")
            logger.info(
                "%s verification (selected=%d, moved=%d, in_both=%d, in_source=%d, missing=%d, elapsed=%.2fs).",
                action, len(subjects), len(moved_uids),
                sum(state == "in both folders" for state in observed.values()),
                sum(state == "still in source" for state in observed.values()),
                sum(state == "missing from both folders" for state in observed.values()),
                monotonic() - started,
            )
            result = self._describe_move(observed, subjects, destination.name)

            def save() -> None:
                self._invalidate_folders(source.id, destination.id)
                if folders is not None:
                    self._save_action_folders(folders)
                if verified.copies:
                    self._cache().save_move_memberships(
                        source, epoch, destination, verified.destination_epoch,
                        verified.copies, moved_uids,
                    )

            self._action_cache_call("cache_write", save)
        except MAILBOX_ERRORS as error:
            logger.warning("%s did not finish (%s).", action, type(error).__name__)
            if isinstance(error, MailboxOutcomeUnknown) and destination is not None:
                self._storage.submit(self._invalidate_folders, source.id, destination.id).result()
            if result:
                return MailboxResult(
                    f"{result} The local cache did not finish updating. Refresh both folders.",
                    online=False,
                )
            return self._mailbox_error(error, action=action)
        moved_all = len(moved_uids) == len(subjects)
        return MailboxResult(
            result, online=moved_all or all(
                state == "still in source" for state in observed.values()
            ),
            action_confirmed=moved_all,
        )

    @staticmethod
    def _describe_move(
        observed: dict[int, MoveState], subjects: dict[int, str], destination: str
    ) -> str:
        moved = sum(state == "moved" for state in observed.values())
        total = len(subjects)
        if moved == total:
            noun = "message" if total == 1 else "messages"
            return f"Moved {total} {noun} to “{destination}” in Gmail."
        details = "\n".join(
            f"“{subject}” (UID {uid}): {observed[uid]}."
            for uid, subject in subjects.items()
        )
        if all(state == "still in source" for state in observed.values()):
            return f"Move failed. Gmail still shows the selection in the source folder.\n{details}"
        return (
            f"Gmail confirmed {moved} of {total} moves to “{destination}”. "
            f"Check both folders before trying again.\n{details}"
        )

    @staticmethod
    def _mailbox_error(error: Exception, *, action: str = "Refresh") -> MailboxResult:
        if isinstance(error, AppPasswordRequired):
            return MailboxResult(str(error), online=False, needs_app_password=True)
        if isinstance(error, MailboxOutcomeUnknown):
            return MailboxResult(str(error), online=False)
        if isinstance(error, MailboxRejected):
            return MailboxResult(str(error), online=True)
        if isinstance(error, RefreshError):
            detail = str(error)
        elif isinstance(error, ssl.SSLCertVerificationError):
            detail = "Could not verify Gmail’s TLS certificate."
        elif isinstance(error, sqlite3.Error):
            detail = "Could not write to the local mail cache."
        elif isinstance(error, (OSError, imaplib.IMAP4.abort)):
            detail = "Could not reach Gmail or the connection was interrupted."
        else:
            detail = "Gmail returned an unexpected mailbox response or message format."
        return MailboxResult(f"{action} failed. {detail}", online=False)

    def cancel(self) -> None:
        self._cancelled.set()

    def disconnect(self) -> Future[None]:
        self.cancel()
        return self._account_worker.submit(self._finish_disconnect)

    def _finish_disconnect(self) -> None:
        # A submission can wait for IMAP readback. Let SMTP drain first.
        self._smtp.submit(lambda: None).result()
        self._network.submit(lambda: None).result()
        self._mailbox_actions.submit(lambda: None).result()
        self._session_access = Access("")

    def remove_account(self, account: str) -> Future[StorageFailure | None]:
        self.cancel()
        self._stop_spam.set()
        self._search.cancel()
        return self._account_worker.submit(self._remove_account, account)

    def _remove_account(self, account: str) -> StorageFailure | None:
        try:
            self._finish_disconnect()
            self._search.wait_for_idle()
            self._spam.submit(lambda: None).result()
            try:
                owner = self._storage.submit(lambda: self._cache().account).result()
            except (OSError, sqlite3.Error):
                return StorageFailure("Could not open the local account data.")
            if not account or owner != account:
                return StorageFailure("The local account has changed.")
            try:
                self._credentials.remove(account)
            except Exception:
                return StorageFailure("Could not remove the saved password from Windows Credential Locker.")
            try:
                self._storage.submit(lambda: self._cache().remove_account(account)).result()
            except (OSError, sqlite3.Error, ValueError):
                return StorageFailure("The saved password was removed. Local data could not be removed. Try again.")
            return None
        finally:
            self._stop_spam.clear()

    def close(self) -> None:
        self.cancel()
        self._account_worker.shutdown(wait=True)
        self._stop_spam.set()
        self._search.close()
        self._smtp.shutdown(wait=True)
        self._network.shutdown(wait=True)
        self._mailbox_actions.shutdown(wait=True)
        self._spam.shutdown(wait=True)
        self._storage.submit(self._close_cache).result()
        self._storage.shutdown(wait=True)

    def _close_cache(self) -> None:
        if self._repository is not None:
            self._repository.close()
