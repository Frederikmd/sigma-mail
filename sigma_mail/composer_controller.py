"""Draft lifecycle, content prefills and template application."""

from collections.abc import Callable
from dataclasses import replace
from typing import Literal
from uuid import uuid4

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QMessageBox

from .composer import ComposerWindow
from .models import AvailableContent, Draft, FieldError, MailRepository, StorageFailure


def prepare_draft(
    sender: str,
    mode: Literal["new", "reply", "forward"] = "new",
    source: AvailableContent | None = None,
) -> Draft:
    draft = Draft(id=f"draft-{uuid4()}", sender=sender)
    if mode == "new":
        return draft
    if source is None:
        raise ValueError("Reply and forward need available source content.")

    headers = source.headers
    if mode == "reply":
        subject = headers.subject
        if not subject.casefold().startswith("re:"):
            subject = f"Re: {subject}"
        references = headers.references
        if headers.internet_message_id:
            references += (headers.internet_message_id,)
        quotation = "\n".join(f"> {line}" for line in source.text.splitlines())
        return replace(
            draft,
            to=headers.reply_to or headers.sender,
            subject=subject,
            body=f"\n\nOn {headers.date:%d %b %Y, %H:%M}, {headers.sender} wrote:\n"
            f"{quotation}",
            references=references,
        )

    subject = headers.subject
    if not subject.casefold().startswith(("fwd:", "fw:")):
        subject = f"Fwd: {subject}"
    forwarded_headers = [
        "Forwarded message:",
        f"From: {headers.sender}",
        f"To: {', '.join(headers.recipients)}",
    ]
    if headers.cc:
        forwarded_headers.append(f"CC: {', '.join(headers.cc)}")
    forwarded_headers.extend(
        [
            f"Date: {headers.date:%d %b %Y, %H:%M %z}",
            f"Subject: {headers.subject}",
        ]
    )
    # BCC is deliberately excluded from destinations and forwarded headers.
    body = "\n\n" + "\n".join(forwarded_headers) + "\n\n" + source.text
    return replace(draft, subject=subject, body=body)


class ComposerController:
    def __init__(
        self,
        repository: MailRepository,
        window: ComposerWindow,
        draft: Draft,
        on_saved: Callable[[str], None],
        saved: bool = False,
        on_submitted: Callable[[str], None] | None = None,
    ) -> None:
        self._repository = repository
        self.window = window
        self._draft = draft
        self._on_saved = on_saved
        self._saved = saved
        self._on_submitted = on_submitted
        self._offline = False
        self._submitting = False
        self._submitted = False
        self._baseline = draft
        if not saved:
            self._baseline = Draft(draft.id, draft.sender)
        self._templates = {
            template.id: template for template in repository.list_templates()
        }
        window.load_draft(draft)
        window.show_templates(tuple(self._templates.values()))
        window.content_changed.connect(self._changed)
        window.save_requested.connect(self.save)
        window.send_requested.connect(self.send)
        window.template_requested.connect(self.apply_template)
        window.close_requested.connect(self.request_close)
        self._changed()
        self.set_simulated_offline(False)

    def current_draft(self) -> Draft:
        return self.window.current_draft(self._draft)

    def is_modified(self) -> bool:
        return self.current_draft() != self._baseline

    def _changed(self) -> None:
        if self._submitted:
            return
        self.window.clear_field_errors()
        modified = self.is_modified()
        self.window.setWindowModified(modified)
        if modified:
            status = "Unsaved changes · Temporary demo draft."
        elif self._saved:
            status = "Draft saved in Drafts for this session only."
        else:
            status = "New temporary draft."
        self.window.save_status.setText(status)

    def save(self) -> bool:
        if self._submitted or self._submitting:
            return False
        draft = self.current_draft()
        result = self._repository.save_draft(draft)
        if isinstance(result, StorageFailure):
            self.window.save_status.setText(f"Draft not saved: {result.reason}")
            return False
        self._baseline = draft
        self._saved = True
        self._changed()
        self._on_saved(result.draft_id)
        return True

    def set_simulated_offline(self, offline: bool) -> None:
        self._offline = offline
        self.window.show_simulation(offline)
        if self._submitted:
            reason = "This snapshot was already submitted in the simulation."
        elif offline:
            reason = "Sending requires a connection. No sending is queued."
        else:
            reason = "Simulated submission only; nothing will actually be sent."
        self.window.set_send_available(
            not offline and not self._submitted and not self._submitting, reason
        )

    def send(self) -> bool:
        if self._offline or self._submitted or self._submitting:
            return False
        self.window.clear_field_errors()
        self._submitting = True
        self.window.set_send_available(False, "Simulating submission.")
        result = self._repository.simulate_submit(self.current_draft())
        self._submitting = False
        self.set_simulated_offline(self._offline)
        if isinstance(result, FieldError):
            self.window.show_field_error(result)
            return False
        if isinstance(result, StorageFailure):
            self.window.save_status.setText(f"Simulation failed: {result.reason}")
            return False
        self._submitted = True
        self._baseline = self.current_draft()
        self.window.setWindowModified(False)
        self.window.show_submitted()
        self.set_simulated_offline(self._offline)
        if self._on_submitted is not None:
            self._on_submitted(result.message_id)
        return True

    def apply_template(self, template_id: str) -> None:
        if self._submitted or self._submitting:
            return
        template = self._templates.get(template_id)
        if template is None:
            return
        current = self.current_draft()
        if current.subject or current.body:
            if not self.window.confirm_template_replace():
                return
        self.window.set_content(template.subject, template.body)

    def request_close(self, event: QCloseEvent) -> None:
        if self.is_modified():
            choice = self.window.ask_close_choice()
            if choice == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if choice == QMessageBox.StandardButton.Save and not self.save():
                event.ignore()
                return
        event.accept()
