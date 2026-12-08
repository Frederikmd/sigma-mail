"""Coordinate Gmail and SQLite operations on their respective workers."""

import imaplib
import sqlite3
import ssl
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from email.utils import make_msgid
from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4

from .gmail_imap import (
    Access,
    AppPasswordRequired,
    CredentialStore,
    GmailInbox,
    MailboxOutcomeUnknown,
    MailboxRejected,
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


@dataclass(frozen=True)
class MailboxResult:
    message: str
    online: bool
    refreshed: bool = False
    needs_app_password: bool = False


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
        self._spam = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spam")
        self._storage = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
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
        except SpamUnavailable as error:
            return str(error)
        except (OSError, sqlite3.Error):
            return "Spam classification could not be saved."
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
            if self._cancelled.is_set():
                return SendResult(error="Reconnect to Gmail before sending.")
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
                self._storage.submit(
                    lambda: self._cache().begin_submission(
                        attempt_id, draft, message_id
                    )
                ).result()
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
        sent_status = ""
        if outcome.state == "accepted":
            self._network.submit(
                self._reconcile_after_send, account, password, attempt_id, message_id
            ).result()
            sent_status = self._storage.submit(self._sent_status, attempt_id).result()
        return SendResult(
            submission=outcome,
            sent_status=sent_status,
            saved_draft=saved,
            blocked=outcome.state != "failed",
        )

    def _reconcile_after_send(
        self, account: str, password: str, attempt_id: str, message_id: str
    ) -> None:
        if self._cancelled.is_set():
            return
        try:
            with self._connect() as inbox:
                inbox.authenticate(account, password)
                self._reconcile_sent(
                    inbox, inbox.list_folders(), ((attempt_id, message_id),)
                )
        except MAILBOX_ERRORS:
            # SMTP acceptance has already been saved. Refresh can retry readback.
            return

    def _sent_status(self, attempt_id: str) -> str:
        try:
            pending = self._cache().unreconciled_sent()
        except (OSError, sqlite3.Error):
            return "Gmail Sent could not be confirmed locally. Refresh Inbox to check again."
        if any(pending_id == attempt_id for pending_id, _ in pending):
            return "Gmail Sent not yet confirmed. Refresh Inbox to check again."
        return "Confirmed in Gmail Sent."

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
                self._storage.submit(
                    self._confirm_sent, attempt_id, provider_id
                ).result()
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
    ) -> Future[MailboxResult]:
        self._cancelled.clear()
        return self._network.submit(
            self._refresh, access, progress, folder_id,
            include_sent=include_sent, include_custom_folders=include_custom_folders,
            on_authenticated=on_authenticated,
        )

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
        account = self._storage.submit(lambda: self._cache().account).result()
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

    def _download(
        self,
        inbox: GmailInbox,
        account: str,
        folder: Folder,
        progress: Callable[[str], None],
    ) -> int:
        if self._cancelled.is_set():
            raise RefreshError("Refresh cancelled.")
        scan = inbox.scan(folder.id)
        observed_uids = None
        if folder.role == "sent":
            observed_uids = scan.uids
            scan = replace(scan, uids=scan.uids[:SENT_DOWNLOAD_LIMIT])
        self._storage.submit(lambda: self._cache().begin_scan(account)).result()
        total = len(scan.uids)
        progress(f"Downloading {folder.name} ({total} messages)…")
        downloaded = 0
        for batch in inbox.batches(scan, self._cancelled):
            self._storage.submit(
                lambda: self._cache().commit_batch(scan.uid_validity, batch, folder.id)
            ).result()
            downloaded += len(batch)
            progress(f"Cached {downloaded} of {total} messages in {folder.name}…")
        if self._cancelled.is_set():
            raise RefreshError("Refresh cancelled.")
        if downloaded != total:
            raise RefreshError(f"Gmail did not return every message in {folder.name}.")
        self._storage.submit(
            lambda: self._cache().finish_scan(
                scan.uid_validity, folder.id, observed_uids=observed_uids
            )
        ).result()
        return downloaded

    def _refresh(
        self,
        access: Access,
        progress: Callable[[str], None],
        folder_id: str,
        *,
        include_sent: bool,
        include_custom_folders: bool,
        on_authenticated: Callable[[], None] | None,
    ) -> MailboxResult:
        try:
            password = self._profile_password(access)
            if self._cancelled.is_set():
                return MailboxResult("Refresh cancelled.", online=False)
            with self._connect() as inbox:
                self._authenticate(inbox, access.account, password)
                if on_authenticated is not None:
                    on_authenticated()
                folders = inbox.list_folders()
                available = {folder.id: folder for folder in folders}
                folder = available.get(folder_id, Folder("inbox", "Inbox"))
                self._storage.submit(
                    lambda: self._cache().save_folders(folders)
                ).result()
                downloaded = self._download(inbox, access.account, folder, progress)
                refresh_status = (
                    f"{folder.name} refreshed. {downloaded} current messages."
                )
                if folder.id == "inbox":
                    junk = [item for item in folders if item.role == "junk"]
                    if len(junk) == 1:
                        downloaded = self._download(
                            inbox, access.account, junk[0], progress
                        )
                        noun = "message" if downloaded == 1 else "messages"
                        refresh_status += f" Downloaded {downloaded} {noun} from Gmail Spam."
                    else:
                        refresh_status += (
                            " Gmail did not identify a single Spam mailbox."
                        )
                if (folder.id == "inbox" or include_sent) and folder.role != "sent":
                    refresh_status += self._refresh_sent(
                        inbox, access.account, folders, progress
                    )
                if include_custom_folders:
                    custom_folders = tuple(
                        item for item in folders if item.role == "mail" and item.id != folder.id
                    )
                    refresh_status += self._refresh_custom_folders(
                        inbox, access.account, custom_folders, progress
                    )
                self._check_connected_work()
                credential_warning = ""
                if access.remember and access.password:
                    try:
                        self._credentials.save(access.account, password)
                    except Exception:
                        credential_warning = (
                            " Could not save to Windows Credential Locker."
                        )
            missing = (
                "Selected folder is no longer listed by Gmail. "
                if folder.id != folder_id
                else ""
            )
            return MailboxResult(
                f"{missing}{refresh_status}{credential_warning}",
                online=True,
                refreshed=True,
            )
        except MAILBOX_ERRORS as error:
            return self._mailbox_error(error)

    def _refresh_sent(
        self,
        inbox: GmailInbox,
        account: str,
        folders: tuple[Folder, ...],
        progress: Callable[[str], None],
    ) -> str:
        sent = [folder for folder in folders if folder.role == "sent"]
        if len(sent) != 1:
            return " Gmail did not identify a single Sent mailbox."
        downloaded = self._download(inbox, account, sent[0], progress)
        noun = "message" if downloaded == 1 else "messages"
        return f" Downloaded {downloaded} {noun} from Gmail Sent."

    def _refresh_custom_folders(
        self,
        inbox: GmailInbox,
        account: str,
        folders: tuple[Folder, ...],
        progress: Callable[[str], None],
    ) -> str:
        if not folders:
            return ""
        failed = []
        for folder in folders:
            try:
                self._download(inbox, account, folder, progress)
            except RefreshError:
                self._check_connected_work()
                failed.append(f"“{folder.name}”")
        status = f" Synced {len(folders) - len(failed)} of {len(folders)} custom Gmail folders."
        if failed:
            status += f" Could not sync {', '.join(failed)}."
        return status

    def create_folder(self, account: str, name: str) -> Future[MailboxResult]:
        return self._network.submit(self._create_folder, Access(account), name)

    def _create_folder(self, access: Access, name: str) -> MailboxResult:
        try:
            password = self._profile_password(access)
            with self._connect() as inbox:
                self._authenticate(inbox, access.account, password)
                folders = inbox.create_folder(name)
        except MAILBOX_ERRORS as error:
            return self._mailbox_error(error, action="Folder creation")
        try:
            self._storage.submit(lambda: self._cache().save_folders(folders)).result()
        except (OSError, sqlite3.Error):
            return MailboxResult(
                "Gmail confirmed the folder. The local cache could not update. Refresh to see it.",
                online=False,
            )
        return MailboxResult(f"Created Gmail folder “{name}”.", online=True)

    def move_messages(
        self,
        account: str,
        source: Folder,
        destination: Folder | None,
        messages: tuple[MessageSummary, ...],
        progress: Callable[[str], None],
    ) -> Future[MailboxResult]:
        return self.move_selection(
            account, ((source, messages),), destination, progress
        )

    def move_selection(
        self,
        account: str,
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        destination: Folder | None,
        progress: Callable[[str], None],
    ) -> Future[MailboxResult]:
        access = Access(account)
        return self._network.submit(
            self._mutate_sources,
            selection,
            partial(
                self._move_messages, access, destination=destination, progress=progress
            ),
        )

    @staticmethod
    def _mutate_sources(
        selection: tuple[tuple[Folder, tuple[MessageSummary, ...]], ...],
        action: Callable[..., MailboxResult],
    ) -> MailboxResult:
        notes = []
        for index, (source, messages) in enumerate(selection):
            result = action(source=source, messages=messages)
            notes.append(result.message)
            if not result.online:
                if index + 1 < len(selection):
                    notes.append(
                        "Messages from other source mailboxes were not changed."
                    )
                return MailboxResult("\n".join(notes), online=False)
        return MailboxResult("\n".join(notes), online=True)

    def trash_messages(
        self,
        account: str,
        source: Folder,
        messages: tuple[MessageSummary, ...],
        progress: Callable[[str], None],
    ) -> Future[MailboxResult]:
        return self.move_messages(account, source, None, messages, progress)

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
    ) -> Future[MailboxResult]:
        return self._network.submit(
            self._mutate_sources,
            selection,
            partial(self._set_read, Access(account), is_read=is_read),
        )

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
            password = self._profile_password(access)
            with self._connect() as inbox:
                self._authenticate(inbox, access.account, password)
                observed = inbox.set_read(source.id, epoch, tuple(subjects), is_read)
        except MAILBOX_ERRORS as error:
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
        try:
            self._storage.submit(
                lambda: self._cache().save_read_states(source.id, epoch, observed)
            ).result()
        except (OSError, sqlite3.Error):
            return MailboxResult(
                f"{result} The local cache could not update. Refresh the folder.",
                online=False,
            )
        return MailboxResult(result, online=len(observed) == total)

    def _move_messages(
        self,
        access: Access,
        source: Folder,
        destination: Folder | None,
        messages: tuple[MessageSummary, ...],
        progress: Callable[[str], None],
    ) -> MailboxResult:
        result = ""
        action = "Move to Trash" if destination is None else "Move"
        try:
            epoch, subjects = self._selected_uids(source, messages)
            password = self._profile_password(access)
            with self._connect() as inbox:
                self._authenticate(inbox, access.account, password)
                if destination is None:
                    folders = inbox.list_folders()
                    self._storage.submit(
                        lambda: self._cache().save_folders(folders)
                    ).result()
                    trash_folders = [
                        folder for folder in folders if folder.role == "trash"
                    ]
                    if len(trash_folders) != 1:
                        raise MailboxRejected(
                            "Gmail did not identify a single Trash folder."
                        )
                    destination = trash_folders[0]
                observed = inbox.move(source.id, destination.id, epoch, tuple(subjects))
                result = self._describe_move(observed, subjects, destination.name)
                if all(state == "still in source" for state in observed.values()):
                    return MailboxResult(result, online=True)
                for folder in (source, destination):
                    self._download(inbox, access.account, folder, progress)
                if source.id == "inbox" and destination.role == "trash":
                    moved_uids = tuple(
                        uid for uid, state in observed.items() if state == "moved"
                    )
                    if moved_uids:
                        self._storage.submit(
                            lambda: self._cache().record_inbox_trash_moves(
                                epoch, moved_uids
                            )
                        ).result()
        except MAILBOX_ERRORS as error:
            if result:
                return MailboxResult(
                    f"{result} The local cache did not finish updating. Refresh both folders.",
                    online=False,
                )
            return self._mailbox_error(error, action=action)
        return MailboxResult(
            result, online=all(state == "moved" for state in observed.values())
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
        self._spam.shutdown(wait=True)
        self._storage.submit(self._close_cache).result()
        self._storage.shutdown(wait=True)

    def _close_cache(self) -> None:
        if self._repository is not None:
            self._repository.close()
