from __future__ import annotations


class KnowdexError(Exception):
    code = "knowdex_error"
    exit_code = 1

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class UsageError(KnowdexError):
    code = "usage_error"
    exit_code = 2


class ParserUnavailable(KnowdexError):
    code = "dependency_missing"
    exit_code = 4


class ParserError(KnowdexError):
    code = "parser_error"
    exit_code = 5


class CorruptData(KnowdexError):
    code = "corrupt_data"
    exit_code = 5


class ValidationError(KnowdexError):
    code = "validation_failed"
    exit_code = 6


class NotFound(KnowdexError):
    code = "not_found"
    exit_code = 5
