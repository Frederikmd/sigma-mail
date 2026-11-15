"""In-memory reads and deliberately fictional fixtures; no persistence or network."""

from datetime import datetime
from dataclasses import replace
from unicodedata import normalize
from uuid import uuid4

from .models import (
    AvailableContent,
    ActionFailure,
    ContentResult,
    Draft,
    DraftSaved,
    Folder,
    FolderMembership,
    FieldError,
    MessageSummary,
    MailTemplate,
    MissingContent,
    StorageFailure,
    SimulatedSubmission,
)
from .validation import has_header_controls, validate_submission

DEMO_SENDER = "Frederik Dybdal <frederik.dybdal@example.org>"


class InMemoryMailRepository:
    def __init__(
        self,
        folders: tuple[Folder, ...],
        messages: tuple[MessageSummary, ...],
        memberships: tuple[FolderMembership, ...],
        content: dict[str, ContentResult],
        templates: tuple[MailTemplate, ...] = (),
        draft_folder_id: str = "folder-drafts",
    ) -> None:
        self._folders = folders
        self._messages = {message.id: message for message in messages}
        self._memberships = memberships
        self._content = dict(content)
        self._searchable_ids = tuple(self._messages)
        self._templates = templates
        self._draft_folder_id = draft_folder_id
        self._drafts: dict[str, Draft] = {}
        self._submitted_ids: set[str] = set()

    def list_folders(self) -> tuple[Folder, ...]:
        return self._folders

    def list_messages(self, folder_id: str) -> tuple[MessageSummary, ...]:
        message_ids = {
            membership.message_id
            for membership in self._memberships
            if membership.folder_id == folder_id
        }
        messages = [self._messages[message_id] for message_id in message_ids]
        return tuple(
            sorted(
                messages, key=lambda message: (message.date, message.id), reverse=True
            )
        )

    def read_body(self, message_id: str) -> ContentResult:
        if message_id not in self._messages:
            return MissingContent("No message with this ID exists in the demo data.")
        return self._content.get(
            message_id,
            MissingContent("Only headers are available in the fictional demo data."),
        )

    def search_downloaded(self, query: str) -> tuple[MessageSummary, ...]:
        needle = normalize("NFC", query).casefold()
        matches = []
        for message_id in self._searchable_ids:
            message = self._messages[message_id]
            fields = [
                message.sender,
                *message.recipients,
                *message.cc,
                *message.bcc,
                message.subject,
            ]
            content = self.read_body(message_id)
            if isinstance(content, AvailableContent):
                fields.append(content.text)
            if any(needle in normalize("NFC", field).casefold() for field in fields):
                matches.append(message)
        return tuple(
            sorted(
                matches, key=lambda message: (message.date, message.id), reverse=True
            )
        )

    def read_draft(self, draft_id: str) -> Draft | None:
        return self._drafts.get(draft_id)

    def save_draft(self, draft: Draft) -> DraftSaved | StorageFailure:
        if self._draft_folder_id not in {folder.id for folder in self._folders}:
            return StorageFailure("The temporary Drafts folder is unavailable.")
        if draft.id in self._messages and draft.id not in self._drafts:
            return StorageFailure("This ID already belongs to a downloaded message.")

        summary = MessageSummary(
            id=draft.id,
            sender=draft.sender,
            recipients=(draft.to,) if draft.to else (),
            subject=draft.subject,
            date=datetime.now().astimezone(),
            is_read=True,
            cc=(draft.cc,) if draft.cc else (),
            bcc=(draft.bcc,) if draft.bcc else (),
            references=draft.references,
            is_draft=True,
        )
        if draft.id not in self._drafts:
            membership = FolderMembership(self._draft_folder_id, draft.id)
            self._memberships += (membership,)
        self._drafts[draft.id] = draft
        self._messages[draft.id] = summary
        self._content[draft.id] = AvailableContent(summary, draft.body)
        return DraftSaved(draft.id)

    def list_templates(self) -> tuple[MailTemplate, ...]:
        return self._templates

    def simulate_submit(
        self, draft: Draft
    ) -> SimulatedSubmission | FieldError | StorageFailure:
        if draft.id in self._submitted_ids:
            return SimulatedSubmission(draft.id)
        recipients = validate_submission(draft)
        if isinstance(recipients, FieldError):
            return recipients
        sent = next((folder for folder in self._folders if folder.role == "sent"), None)
        if sent is None:
            return StorageFailure("The demo Sent folder is unavailable.")
        if draft.id in self._messages and draft.id not in self._drafts:
            return StorageFailure("This ID already belongs to an ordinary message.")
        summary = MessageSummary(
            id=draft.id,
            sender=draft.sender,
            recipients=recipients.to,
            cc=recipients.cc,
            bcc=recipients.bcc,
            subject=draft.subject,
            date=datetime.now().astimezone(),
            is_read=True,
            references=draft.references,
            is_simulated_submission=True,
        )
        self._messages[draft.id] = summary
        self._content[draft.id] = AvailableContent(summary, draft.body)
        self._memberships = tuple(
            membership
            for membership in self._memberships
            if membership.message_id != draft.id
        ) + (
            FolderMembership(sent.id, draft.id),
        )
        self._drafts.pop(draft.id, None)
        self._submitted_ids.add(draft.id)
        self._searchable_ids += (draft.id,)
        return SimulatedSubmission(draft.id)

    def move_message(
        self, message_id: str, destination_id: str, source_folder_id: str | None
    ) -> ActionFailure | None:
        message = self._messages.get(message_id)
        if message is None or message.is_draft:
            return ActionFailure("Select an ordinary demo message.")
        destination = next(
            (folder for folder in self._folders if folder.id == destination_id), None
        )
        if destination is None or destination.id == self._draft_folder_id:
            return ActionFailure(
                "Choose a message folder; Drafts is local to composers."
            )
        if source_folder_id is not None:
            source = FolderMembership(source_folder_id, message_id)
            if source not in self._memberships:
                return ActionFailure("The message is no longer in the selected folder.")
        if source_folder_id == destination_id:
            return None
        memberships = tuple(
            membership
            for membership in self._memberships
            if not (
                membership.message_id == message_id
                and (
                    source_folder_id is None or membership.folder_id == source_folder_id
                )
            )
        )
        target = FolderMembership(destination_id, message_id)
        if target not in memberships:
            memberships += (target,)
        self._memberships = memberships
        return None

    def trash_message(self, message_id: str) -> ActionFailure | None:
        trash = next(
            (folder for folder in self._folders if folder.role == "trash"), None
        )
        if trash is None:
            return ActionFailure("The demo Trash folder is unavailable.")
        return self.move_message(message_id, trash.id, None)

    def create_folder(self, name: str) -> Folder | ActionFailure:
        name = normalize("NFC", name.strip())
        if not name:
            return ActionFailure("Enter a folder name.")
        if has_header_controls(name) or "/" in name or "\\" in name:
            return ActionFailure(
                "Use a flat name without slashes or control characters."
            )
        existing_names = {
            normalize("NFC", folder.name.strip()).casefold() for folder in self._folders
        }
        if name.casefold() in existing_names:
            return ActionFailure(
                "A folder with that name already exists (ignoring case)."
            )
        folder = Folder(f"folder-{uuid4()}", name)
        self._folders += (folder,)
        return folder

    def set_read(self, message_id: str, is_read: bool) -> ActionFailure | None:
        message = self._messages.get(message_id)
        if message is None or message.is_draft:
            return ActionFailure("Select an ordinary demo message.")
        summary = replace(message, is_read=is_read)
        self._messages[message_id] = summary
        content = self._content.get(message_id)
        if isinstance(content, AvailableContent):
            self._content[message_id] = replace(content, headers=summary)
        return None


def create_demo_repository() -> InMemoryMailRepository:
    folders = (
        Folder("folder-inbox", "Inbox"),
        Folder("folder-sent", "Sent", "sent"),
        Folder("folder-drafts", "Drafts", "drafts"),
        Folder("folder-trash", "Trash", "trash"),
        Folder("folder-project", "Project"),
    )
    messages = (
        MessageSummary(
            "mail-review",
            "Lukas <lukas@example.org>",
            (
                "Frederik Dybdal <frederik.dybdal@example.org>",
                "Torsten Jacobi <torsten.jacobi@example.org>",
            ),
            "Design review on Thursday",
            datetime.fromisoformat("2026-10-30T10:15:00+01:00"),
            False,
            cc=("Daniel Frost <daniel.frost@example.org>",),
            reply_to="Lukas <lukas@example.org>",
            internet_message_id="<review-20261030@example.org>",
            references=("<planning-20261025@example.org>",),
        ),
        MessageSummary(
            "mail-notes",
            "Bertram Obel <bertram.obel@example.org>",
            (
                "Daniel Frost <daniel.frost@example.org>",
                "Frederik Dybdal <frederik.dybdal@example.org>",
                "Torsten Jacobi <torsten.jacobi@example.org>",
            ),
            "Meeting notes",
            datetime.fromisoformat("2026-10-29T14:30:00+01:00"),
            True,
        ),
        MessageSummary(
            "mail-missing",
            "Daniel Frost <daniel.frost@example.org>",
            ("Frederik Dybdal <frederik.dybdal@example.org>",),
            "Room reservation (body unavailable)",
            datetime.fromisoformat("2026-10-28T09:00:00+01:00"),
            False,
        ),
        MessageSummary(
            "mail-sent",
            "Frederik Dybdal <frederik.dybdal@example.org>",
            ("Lukas <lukas@example.org>",),
            "Prototype ready for review",
            datetime.fromisoformat("2026-10-27T16:45:00+01:00"),
            True,
            cc=(
                "Daniel Frost <daniel.frost@example.org>",
                "Bertram Obel <bertram.obel@example.org>",
                "Torsten Jacobi <torsten.jacobi@example.org>",
            ),
        ),
        MessageSummary(
            "mail-project",
            "Torsten Jacobi <torsten.jacobi@example.org>",
            (
                "Daniel Frost <daniel.frost@example.org>",
                "Frederik Dybdal <frederik.dybdal@example.org>",
                "Bertram Obel <bertram.obel@example.org>",
            ),
            "Project checklist",
            datetime.fromisoformat("2026-10-26T11:00:00+01:00"),
            True,
        ),
    )
    memberships = (
        FolderMembership("folder-inbox", "mail-review"),
        FolderMembership("folder-project", "mail-review"),
        FolderMembership("folder-inbox", "mail-notes"),
        FolderMembership("folder-inbox", "mail-missing"),
        FolderMembership("folder-sent", "mail-sent"),
        FolderMembership("folder-project", "mail-project"),
    )
    bodies = {
        "mail-review": (
            "Hi everyone,\n\nPlease bring the mailbox diagrams to our design review "
            "on Thursday. We will walk through folder selection and reading a "
            "message together. As your client, I would like to give the development "
            "team feedback on the proposed workflows.\n\nBest,\nLukas\n\n"
            "This is a fictional example email."
        ),
        "mail-notes": (
            "Hello development team,\n\nOur next increment is the read-only mailbox. "
            "We agreed to review the small implementation before planning "
            "the next stage.\n\nBertram Obel"
        ),
        "mail-sent": (
            "Hi Lukas,\n\nOur development team has the fictional prototype ready "
            "for your review as our client. "
            "Let's check the three resizable panes together.\n\nFrederik Dybdal"
        ),
        "mail-project": (
            "Project checklist for the developers: Daniel, Frederik, Bertram and "
            "Torsten.\n\n- Review the folder list.\n"
            "- Select an email using the keyboard.\n"
            "- Check the empty-folder and unavailable-content states.\n\nTorsten Jacobi"
        ),
    }
    content: dict[str, ContentResult] = {
        message.id: AvailableContent(message, bodies[message.id])
        for message in messages
        if message.id in bodies
    }
    templates = (
        MailTemplate(
            "template-update",
            "Project update",
            "Project update",
            "Hello Lukas,\n\nHere is the latest project update from our development "
            "team.\n\n"
            "Completed:\nNext steps:\nQuestions:\n\nBest regards,\nFrederik Dybdal",
        ),
        MailTemplate(
            "template-meeting",
            "Meeting request",
            "Meeting request",
            "Hello Lukas,\n\nCould we arrange a meeting for you, as our client, "
            "to review the development team's progress?\n\n"
            "Suggested time:\nTopics:\n\nBest regards,\nFrederik Dybdal",
        ),
        MailTemplate(
            "template-thanks",
            "Thank you for your feedback",
            "Thank you for your feedback",
            "Hello Lukas,\n\nThank you for reviewing our prototype as our client. "
            "Our development team will discuss "
            "your feedback in our next group meeting.\n\nBest regards,\nFrederik Dybdal",
        ),
    )
    return InMemoryMailRepository(folders, messages, memberships, content, templates)
