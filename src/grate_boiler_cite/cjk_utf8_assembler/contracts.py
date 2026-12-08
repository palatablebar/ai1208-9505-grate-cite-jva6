from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class Utf8AnomalyKind(str, Enum):
    STRAY_CONTINUATION = "stray_continuation"
    OVERLONG_SEQUENCE = "overlong_sequence"
    SURROGATE_CODEPOINT = "surrogate_codepoint"
    OUT_OF_RANGE = "out_of_range"
    TRUNCATED_SEQUENCE = "truncated_sequence"
    INVALID_LEAD_BYTE = "invalid_lead_byte"


@dataclass(frozen=True)
class Utf8AssemblerConfig:
    strip_leading_bom: bool = True
    replacement_char: str = "\ufffd"

    def validate(self) -> None:
        if len(self.replacement_char) != 1:
            raise ValueError("replacement_char must be a single Unicode character")


@dataclass(frozen=True)
class Utf8DecodeAnomaly:
    kind: Utf8AnomalyKind
    byte_start: int
    byte_end: int
    char_offset: int
    raw_hex: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_offset": self.char_offset,
            "raw_hex": self.raw_hex,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AssembledChar:
    char: str
    byte_start: int
    byte_end: int
    char_offset: int
    is_combining: bool
    grapheme_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "char": self.char,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_offset": self.char_offset,
            "is_combining": self.is_combining,
            "grapheme_index": self.grapheme_index,
        }


@dataclass(frozen=True)
class AssemblerBatch:
    text: str
    chars: tuple[AssembledChar, ...]
    anomalies: tuple[Utf8DecodeAnomaly, ...]
    bom_stripped: bool
    bytes_consumed: int
    pending_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "char_count": len(self.chars),
            "anomaly_count": len(self.anomalies),
            "anomalies": [a.to_dict() for a in self.anomalies],
            "bom_stripped": self.bom_stripped,
            "bytes_consumed": self.bytes_consumed,
            "pending_bytes": self.pending_bytes,
        }
