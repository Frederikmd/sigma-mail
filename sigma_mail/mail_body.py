"""MIME body extraction matching the experiment's version 1 body selection."""

from email.message import Message
from unicodedata import normalize

from bs4 import BeautifulSoup


def _decode(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        value = part.get_payload()
        return value if isinstance(value, str) else ""
    for charset in (part.get_content_charset(), "utf-8", "windows-1252"):
        if charset:
            try:
                return payload.decode(charset)
            except (UnicodeError, LookupError):
                continue
    return payload.decode("utf-8", errors="replace")


def _usable(text: str) -> bool:
    return bool(normalize("NFKC", text).replace("\x00", "").strip())


def body_text(part: Message) -> tuple[str, str | None]:
    if part.get_content_disposition() == "attachment" or part.get_filename():
        return "", None
    if part.get_content_maintype() == "message":
        return "", None
    kind = part.get_content_type()
    if part.is_multipart():
        children = part.get_payload()
        if not isinstance(children, list) or not children:
            return "", None
        if kind == "multipart/related":
            start = part.get_param("start")
            root = next(
                (
                    child
                    for child in children
                    if start and child.get("Content-ID") == start
                ),
                children[0],
            )
            return body_text(root)
        candidates = [
            (text, mode)
            for child in children
            for text, mode in (body_text(child),)
            if _usable(text)
        ]
        if kind == "multipart/alternative":
            for preferred in ("plain", "html"):
                for text, mode in candidates:
                    if mode == preferred:
                        return text, mode
            return "", None
        if not candidates:
            return "", None
        mode = "plain" if any(mode == "plain" for _, mode in candidates) else "html"
        return "\n".join(text for text, _ in candidates), mode
    if kind == "text/plain":
        return _decode(part), "plain"
    if kind == "text/html":
        soup = BeautifulSoup(_decode(part), "html.parser")
        for node in soup(["script", "style", "head", "template"]):
            node.decompose()
        return soup.get_text(separator=" "), "html"
    return "", None


def extract_body(part: Message) -> str | None:
    # Keep display whitespace; the experiment normalizes again before inference.
    text, _ = body_text(part)
    return text if _usable(text) else None
