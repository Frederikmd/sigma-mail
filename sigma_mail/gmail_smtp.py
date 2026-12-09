"""One Gmail submission using a separate, certificate-validated SMTP session."""

import re
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .action_trace import smtp_call
from .models import Draft, Submission
from .validation import ParsedRecipients

UNCERTAIN_MESSAGE = "Submission outcome unknown. Check Gmail Sent before sending again."


class SMTPPreflightError(Exception):
    """A failure before submitting any message data."""


@contextmanager
def gmail_session(account: str, password: str) -> Iterator[smtplib.SMTP_SSL]:
    try:
        session = smtp_call(
            "SMTP connect", smtplib.SMTP_SSL, "smtp.gmail.com", 465,
            timeout=15, context=ssl.create_default_context(),
        )
    except ssl.SSLCertVerificationError:
        raise SMTPPreflightError("Could not verify Gmail's SMTP certificate.") from None
    except OSError:
        raise SMTPPreflightError("Could not connect to Gmail SMTP.") from None
    try:
        try:
            smtp_call("LOGIN", session.login, account, password)
        except smtplib.SMTPAuthenticationError:
            raise SMTPPreflightError("Gmail rejected the SMTP app password.") from None
        except OSError:
            raise SMTPPreflightError("Could not sign in to Gmail SMTP.") from None
        yield session
    finally:
        # A connection close after the final reply cannot change an accepted send.
        try:
            session.close()
        except OSError:
            pass


def prepare_message(
    account: str,
    draft: Draft,
    recipients: ParsedRecipients,
    *,
    message_id: str | None = None,
) -> tuple[tuple[str, ...], bytes]:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = account
    if recipients.to:
        message["To"] = ", ".join(recipients.to)
    if recipients.cc:
        message["Cc"] = ", ".join(recipients.cc)
    message["Subject"] = draft.subject
    message["Date"] = formatdate()
    message["Message-ID"] = message_id or make_msgid(domain=account.rsplit("@", 1)[-1])
    if draft.references:
        message["References"] = " ".join(draft.references)
    message.set_content(draft.body, cte="quoted-printable")
    bcc = policy.SMTP.header_factory("Bcc", ", ".join(recipients.bcc))
    addresses = tuple(
        dict.fromkeys(
            address.addr_spec
            for header in (message["To"], message["Cc"], bcc)
            if header is not None
            for address in header.addresses
        )
    )
    data = re.sub(rb"(?m)^\.", b"..", message.as_bytes())
    if not data.endswith(b"\r\n"):
        data += b"\r\n"
    return addresses, data + b".\r\n"


def submit(
    session: smtplib.SMTP, account: str, addresses: tuple[str, ...], data: bytes
) -> Submission:
    try:
        code, _ = smtp_call("MAIL FROM", session.mail, account)
        if code != 250:
            return Submission("failed", f"Gmail rejected the sender (SMTP {code}).")
        for index, address in enumerate(addresses, 1):
            code, _ = smtp_call("RCPT TO", session.rcpt, address)
            if code not in (250, 251, 252):
                return Submission(
                    "failed", f"Gmail rejected recipient {index} (SMTP {code})."
                )
        code, _ = smtp_call("DATA", session.docmd, "DATA")
        if code != 354:
            return Submission("failed", f"Gmail refused message data (SMTP {code}).")
    except OSError:
        return Submission("failed", "SMTP connection lost before sending message data.")

    try:
        smtp_call("transfer", session.send, data)
        code, _ = smtp_call("final reply", session.getreply)
    except OSError:
        return Submission("uncertain", UNCERTAIN_MESSAGE)
    if code == 250:
        return Submission("accepted", "Gmail accepted the submission.")
    if 400 <= code < 600:
        return Submission("failed", f"Gmail rejected the message (SMTP {code}).")
    return Submission("uncertain", UNCERTAIN_MESSAGE)
