"""Compile literal and advanced search predicates inside the search process."""

import re
from collections.abc import Callable
from unicodedata import normalize

Fields = dict[str, tuple[str, ...]]
Predicate = Callable[[Fields], bool]


class InvalidQuery(ValueError):
    pass


def compile_query(query: str, advanced: bool) -> Predicate:
    if not query.strip():
        raise InvalidQuery("Enter a search query.")
    if advanced:
        try:
            return QueryParser(query).parse()
        except RecursionError:
            raise InvalidQuery("The query has too many nested conditions.") from None
    needle = normalize("NFC", query).casefold()
    return lambda fields: any(
        needle in value.casefold() for values in fields.values() for value in values
    )


class QueryParser:
    _field = re.compile(r"(sender|recipient|body)\s*:\s*")

    def __init__(self, source: str) -> None:
        self.source = source
        self.position = 0

    def parse(self) -> Predicate:
        predicate = self._or()
        self._space()
        if self.position < len(self.source):
            raise self._error("Expected AND, OR, or the end of the query")
        return predicate

    def _space(self) -> None:
        while self.position < len(self.source) and self.source[self.position].isspace():
            self.position += 1

    def _consume(self, token: str) -> bool:
        self._space()
        if not self.source.startswith(token, self.position):
            return False
        end = self.position + len(token)
        if token.isalpha() and end < len(self.source):
            following = self.source[end]
            if following.isalnum() or following == "_":
                return False
        self.position = end
        return True

    def _or(self) -> Predicate:
        clauses = [self._and()]
        while self._consume("OR"):
            clauses.append(self._and())
        return lambda fields: any(clause(fields) for clause in clauses)

    def _and(self) -> Predicate:
        clauses = [self._unary()]
        while self._consume("AND"):
            clauses.append(self._unary())
        return lambda fields: all(clause(fields) for clause in clauses)

    def _unary(self) -> Predicate:
        if self._consume("NOT"):
            predicate = self._unary()
            return lambda fields: not predicate(fields)
        if self._consume("("):
            predicate = self._or()
            if not self._consume(")"):
                raise self._error("Expected a closing parenthesis")
            return predicate
        return self._condition()

    def _condition(self) -> Predicate:
        match = self._field.match(self.source, self.position)
        if match is None:
            raise self._error("Expected sender, recipient, or body followed by a colon")
        field = match[1]
        self.position = match.end()
        delimiter = self.source[self.position : self.position + 1]
        if delimiter not in ('"', "/"):
            raise self._error('Use "text" or /pattern/ after the field')
        value = normalize("NFC", self._delimited(delimiter))
        if delimiter == '"':
            needle = value.casefold()
            return lambda fields: any(
                needle in text.casefold() for text in fields[field]
            )
        try:
            pattern = re.compile(value)
        except (re.error, OverflowError) as error:
            raise InvalidQuery(f"Invalid {field} regex. {error}") from None
        return lambda fields: any(pattern.search(text) for text in fields[field])

    def _delimited(self, delimiter: str) -> str:
        self.position += 1
        pieces = []
        while self.position < len(self.source):
            character = self.source[self.position]
            self.position += 1
            if character == delimiter:
                return "".join(pieces)
            if character == "\\" and self.position < len(self.source):
                following = self.source[self.position]
                self.position += 1
                if following == delimiter or (delimiter == '"' and following == "\\"):
                    pieces.append(following)
                else:
                    pieces.append(character + following)
            else:
                pieces.append(character)
        raise self._error(f"Expected a closing {delimiter}")

    def _error(self, message: str) -> InvalidQuery:
        return InvalidQuery(f"{message} at character {self.position + 1}.")
