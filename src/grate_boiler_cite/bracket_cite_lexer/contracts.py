from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class LexState(str, Enum):
    NARRATIVE = "narrative"
    IN_CITE = "in_cite"
    IN_ADJUST = "in_adjust"
    RESYNC_CITE = "resync_cite"
    RESYNC_ADJUST = "resync_adjust"


class LexTokenKind(str, Enum):
    TEXT = "text"
    CITE_OPEN = "cite_open"
    CITE_BODY = "cite_body"
    CITE_CLOSE = "cite_close"
    ADJUST_OPEN = "adjust_open"
    ADJUST_BODY = "adjust_body"
    ADJUST_CLOSE = "adjust_close"
    LEX_FAULT = "lex_fault"


class LexFaultCode(str, Enum):
    EXCESSIVE_NESTING = "EXCESSIVE_NESTING"
    UNCLOSED_FRAME = "UNCLOSED_FRAME"
    TRUNCATED_EOF_FRAME = "TRUNCATED_EOF_FRAME"
    FRAME_TOO_LARGE = "MALFORMED_SYNTAX"


@dataclass(frozen=True)
class LexerConfig:
    max_nesting_depth: int = 4
    max_frame_chars: int = 16384

    def validate(self) -> None:
        if self.max_nesting_depth < 1:
            raise ValueError("max_nesting_depth must be >= 1")
        if self.max_frame_chars < 64:
            raise ValueError("max_frame_chars must be >= 64")


@dataclass(frozen=True)
class LexToken:
    kind: LexTokenKind
    text: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    fault_code: LexFaultCode | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "text": self.text,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "fault_code": None if self.fault_code is None else self.fault_code.value,
            "detail": self.detail,
        }
