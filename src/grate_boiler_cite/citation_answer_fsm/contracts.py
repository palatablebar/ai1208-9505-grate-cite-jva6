from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class FsmState(str, Enum):
    NARRATIVE = "narrative"
    COLLECTING_CITE = "collecting_cite"
    COLLECTING_ADJUST = "collecting_adjust"


class FsmEventKind(str, Enum):
    NARRATIVE_DELTA = "narrative_delta"
    CITATION_FRAME = "citation_frame"
    ADJUSTMENT_FRAME = "adjustment_frame"
    PARSE_FAULT = "parse_fault"


@dataclass(frozen=True)
class FsmConfig:
    max_nesting_depth: int = 4
    max_frame_chars: int = 16384

    def validate(self) -> None:
        if self.max_nesting_depth < 1:
            raise ValueError("max_nesting_depth must be >= 1")
        if self.max_frame_chars < 64:
            raise ValueError("max_frame_chars must be >= 64")


@dataclass(frozen=True)
class NarrativeDelta:
    text: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": FsmEventKind.NARRATIVE_DELTA.value,
            "text": self.text,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class CitationFrame:
    doc_id: str
    revision: str
    clause_ref: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int

    def citation_key(self) -> str:
        return f"{self.doc_id}#{self.revision}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": FsmEventKind.CITATION_FRAME.value,
            "doc_id": self.doc_id,
            "revision": self.revision,
            "citation_key": self.citation_key(),
            "clause_ref": self.clause_ref,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class AdjustmentFrame:
    unit: str
    param: str
    delta_pct: float
    furnace_temp_c: float
    target_o2_pct: float
    grate_speed_hz: float | None
    bed_height_mm: float | None
    ref_cites: tuple[str, ...]
    idempotency_key: str
    remark: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    raw_snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": FsmEventKind.ADJUSTMENT_FRAME.value,
            "unit": self.unit,
            "param": self.param,
            "delta_pct": self.delta_pct,
            "furnace_temp_c": self.furnace_temp_c,
            "target_o2_pct": self.target_o2_pct,
            "grate_speed_hz": self.grate_speed_hz,
            "bed_height_mm": self.bed_height_mm,
            "ref_cites": list(self.ref_cites),
            "idempotency_key": self.idempotency_key,
            "remark": self.remark,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class ParseFaultEvent:
    reason_code: str
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int
    snippet: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": FsmEventKind.PARSE_FAULT.value,
            "reason_code": self.reason_code,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "snippet": self.snippet,
            "detail": self.detail,
        }


ParsedEvent = NarrativeDelta | CitationFrame | AdjustmentFrame | ParseFaultEvent
