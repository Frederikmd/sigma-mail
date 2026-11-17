"""Qt-independent models and repository operations used by the prototype."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True)
class Folder:
    id: str
    name: str
    role: Literal["mail", "drafts", "sent", "trash", "junk"] = "mail"
    provider_present: bool = True


@dataclass(frozen=True)
class MessageSummary:
    id: str
    sender: str
    recipients: tuple[str, ...]
    subject: str
    date: datetime
    is_read: bool
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    reply_to: str | None = None
    internet_message_id: str | None = None
    references: tuple[str, ...] = ()
    is_draft: bool = False
    is_simulated_submission: bool = False
    provider_present: bool = True
    submission_locked: bool = False
    gmail_message_id: str | None = None


@dataclass(frozen=True)
class GmailReadState:
    gmail_message_id: str
    is_read: bool


@dataclass(frozen=True)
class FolderMembership:
    folder_id: str
    message_id: str


@dataclass(frozen=True)
class AvailableContent:
    headers: MessageSummary
    text: str
    completeness: Literal["complete", "partial"] = "complete"


@dataclass(frozen=True)
class MissingContent:
    coverage: str


@dataclass(frozen=True)
class StorageFailure:
    reason: str


ContentResult = AvailableContent | MissingContent | StorageFailure


@dataclass(frozen=True)
class Draft:
    id: str
    sender: str
    # Draft address fields preserve unfinished input exactly, without validation.
    to: str = ""
    cc: str = ""
    bcc: str = ""
    subject: str = ""
    body: str = ""
    references: tuple[str, ...] = ()


@dataclass(frozen=True)
class DraftSaved:
    draft_id: str


@dataclass(frozen=True)
class Submission:
    state: Literal["accepted", "failed", "uncertain"]
    message: str


@dataclass(frozen=True)
class SendResult:
    submission: Submission | None = None
    error: str = ""
    saved_draft: Draft | None = None
    blocked: bool = False
    sent_status: str = ""


@dataclass(frozen=True)
class FieldError:
    field: Literal["to", "cc", "bcc", "subject"]
    message: str


@dataclass(frozen=True)
class SimulatedSubmission:
    message_id: str


@dataclass(frozen=True)
class ActionFailure:
    reason: str


@dataclass(frozen=True)
class MailTemplate:
    id: str
    name: str
    subject: str
    body: str
    recipients: tuple[str, ...] = ()


class MailRepository(Protocol):
    """Only implemented operations; no Qt or storage-specific types."""

    def list_folders(self) -> tuple[Folder, ...]: ...

    def list_messages(self, folder_id: str) -> tuple[MessageSummary, ...]: ...

    def read_body(self, message_id: str) -> ContentResult: ...

    def search_downloaded(self, query: str) -> tuple[MessageSummary, ...]: ...

    def read_draft(self, draft_id: str) -> Draft | None: ...

    def save_draft(self, draft: Draft) -> DraftSaved | StorageFailure: ...

    def list_templates(self) -> tuple[MailTemplate, ...]: ...

    def simulate_submit(
        self, draft: Draft
    ) -> SimulatedSubmission | FieldError | StorageFailure: ...

    def move_message(
        self, message_id: str, destination_id: str, source_folder_id: str | None
    ) -> ActionFailure | None: ...

    def trash_message(self, message_id: str) -> ActionFailure | None: ...

    def create_folder(self, name: str) -> Folder | ActionFailure: ...

    def set_read(self, message_id: str, is_read: bool) -> ActionFailure | None: ...
