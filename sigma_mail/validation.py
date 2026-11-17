"""Syntax-only validation for the prototype's documented address subset."""

import re
from dataclasses import dataclass
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.parser import Parser

from .models import Draft, FieldError

LOCAL_PART = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
)
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


@dataclass(frozen=True)
class ParsedRecipients:
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]


def has_header_controls(value: str) -> bool:
    return any(
        ord(character) < 32
        or ord(character) == 127
        or character in "\u0085\u2028\u2029"
        for character in value
    )


def parse_recipients(value: str) -> tuple[str, ...]:
    """Parse comma-separated mailboxes, then check each local part and domain."""
    return tuple(str(address) for address in _parse_addresses(value))


def recipient_keys(value: str) -> tuple[str, ...]:
    """Match parsed mailboxes by exact local part and normalized domain."""
    return tuple(
        f"{address.username}@{address.domain.lower()}"
        for address in _parse_addresses(value)
    )


def _parse_addresses(value: str) -> tuple[Address, ...]:
    if has_header_controls(value):
        raise ValueError("Line breaks and control characters are not allowed.")
    value = value.strip()
    if not value:
        return ()
    if value.endswith(","):
        raise ValueError("Enter an address after the final comma.")
    try:
        header = Parser(policy=policy.default).parsestr(f"To: {value}\n\n")["To"]
        if header.defects or any(
            group.display_name is not None for group in header.groups
        ):
            raise ValueError(
                "Use comma-separated addresses, such as john.doe@example.org."
            )
        addresses = header.addresses
    except (IndexError, TypeError, AttributeError, HeaderParseError) as error:
        # Python 3.11's tolerant parser can raise IndexError for an unfinished '@'.
        raise ValueError(
            "Enter a complete address, such as john.doe@example.org."
        ) from error

    if not addresses:
        raise ValueError("Enter a complete address, such as john.doe@example.org.")
    for address in addresses:
        if has_header_controls(str(address)):
            raise ValueError("Decoded display names cannot contain control characters.")
        local = address.username
        domain = address.domain
        labels = domain.split(".")
        if (
            not LOCAL_PART.fullmatch(local)
            or len(local) > 64
            or len(domain) > 253
            or len(address.addr_spec) > 254
            or len(labels) < 2
            or any(not DOMAIN_LABEL.fullmatch(label) for label in labels)
        ):
            raise ValueError(
                "Use an address with a dotted domain, such as " "john.doe@example.org."
            )
    return addresses


def validate_submission(draft: Draft) -> ParsedRecipients | FieldError:
    recipients = {}
    for field in ("to", "cc", "bcc"):
        try:
            recipients[field] = parse_recipients(getattr(draft, field))
        except ValueError as error:
            return FieldError(field, str(error))
    if not any(recipients.values()):
        return FieldError("to", "Enter at least one recipient in To, CC or BCC.")
    if has_header_controls(draft.subject):
        return FieldError(
            "subject", "Line breaks and control characters are not allowed."
        )
    return ParsedRecipients(**recipients)
