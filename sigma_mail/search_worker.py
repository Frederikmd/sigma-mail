"""Read downloaded mail and evaluate a query in an isolated process."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from email.utils import getaddresses
from multiprocessing.connection import Connection
from pathlib import Path
from unicodedata import normalize

from .inbox_cache import InboxCache
from .models import MessageSummary
from .search_query import InvalidQuery, compile_query


@dataclass(frozen=True)
class SearchOutcome:
    messages: tuple[MessageSummary, ...] = ()
    missing_bodies: int = 0
    error: str = ""
    local_sent_ids: frozenset[str] = frozenset()


def _address_fields(headers: tuple[str, ...]) -> tuple[str, ...]:
    values = list(headers)
    for name, address in getaddresses(headers):
        values.extend(value for value in (name, address) if value)
    return tuple(normalize("NFC", value) for value in dict.fromkeys(values))


def search_cache(path: Path, query: str, advanced: bool) -> SearchOutcome:
    try:
        matches = compile_query(query, advanced)
    except InvalidQuery as error:
        return SearchOutcome(error=f"Invalid query. {error}")

    try:
        with closing(InboxCache(path, read_only=True)) as cache:
            records = cache.search_records()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return SearchOutcome(error="Could not read the local mail cache.")

    found: dict[str, MessageSummary] = {}
    identities = set()
    with_body = set()
    local_sent = set()
    for record in records:
        message = record.summary
        identity = message.gmail_message_id or message.id
        identities.add(identity)
        if record.body is not None:
            with_body.add(identity)
        fields = {
            "sender": _address_fields((message.sender,)),
            "recipient": _address_fields(
                (*message.recipients, *message.cc, *message.bcc)
            ),
            "body": () if record.body is None else (normalize("NFC", record.body),),
        }
        if matches(fields):
            previous = found.get(identity)
            if previous is None or record.local_sent or (
                message.provider_present and not previous.provider_present
                and previous.id not in local_sent
            ):
                found[identity] = message
            if record.local_sent:
                local_sent.add(message.id)
    messages = tuple(
        sorted(found.values(), key=lambda mail: (mail.date, mail.id), reverse=True)
    )
    return SearchOutcome(
        messages, len(identities - with_body), local_sent_ids=frozenset(local_sent)
    )


def run_search(path: Path, query: str, advanced: bool, response: Connection) -> None:
    with response:
        response.send(search_cache(path, query, advanced))
