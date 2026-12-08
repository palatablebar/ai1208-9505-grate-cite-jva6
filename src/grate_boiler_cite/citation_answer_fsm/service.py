from __future__ import annotations

import json
import math
import re
from collections import deque
from typing import Any, Iterable

from grate_boiler_cite.bracket_cite_lexer.contracts import LexToken, LexTokenKind
from grate_boiler_cite.citation_answer_fsm.contracts import (
    AdjustmentFrame,
    CitationFrame,
    FsmConfig,
    FsmState,
    NarrativeDelta,
    ParseFaultEvent,
    ParsedEvent,
)

_DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_NUMERIC_STR_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$"
)


def parse_numeric_value(raw: Any, field_name: str) -> float:
    """Parse strict finite numeric value, supporting thousand-separated numeric strings."""
    if isinstance(raw, bool):
        raise ValueError(f"field '{field_name}' must be numeric, not boolean")
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        compact = raw.strip()
        if not _NUMERIC_STR_RE.fullmatch(compact):
            raise ValueError(f"field '{field_name}' has invalid numeric literal: {raw!r}")
        val = float(compact.replace(",", ""))
    else:
        raise ValueError(f"field '{field_name}' must be a number or numeric string")
    if not math.isfinite(val):
        raise ValueError(f"field '{field_name}' must be finite")
    return val


def _json_depth(obj: Any, depth: int = 0) -> int:
    if isinstance(obj, dict):
        if not obj:
            return depth + 1
        return max(_json_depth(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        if not obj:
            return depth + 1
        return max(_json_depth(item, depth + 1) for item in obj)
    return depth


def _unescape_cite_clause(text: str) -> str:
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] == "\\" and idx + 1 < length and text[idx + 1] in {"[", "]", "|", "\\"}:
            out.append(text[idx + 1])
            idx += 2
        else:
            out.append(text[idx])
            idx += 1
    return "".join(out)


def canonicalize_events(events: Iterable[ParsedEvent]) -> list[dict[str, Any]]:
    """Coalesce adjacent NarrativeDelta items into chunk-invariant canonical event dicts."""
    canonical: list[dict[str, Any]] = []
    for ev in events:
        if isinstance(ev, NarrativeDelta):
            if (
                canonical
                and canonical[-1]["kind"] == "narrative_delta"
                and canonical[-1]["byte_end"] == ev.byte_start
                and canonical[-1]["char_end"] == ev.char_start
            ):
                canonical[-1]["text"] += ev.text
                canonical[-1]["byte_end"] = ev.byte_end
                canonical[-1]["char_end"] = ev.char_end
            else:
                canonical.append(ev.to_dict())
        else:
            canonical.append(ev.to_dict())
    return canonical


class CitationAnswerFsm:
    """Three-state parser converting lexer tokens into narrative, citation, adjustment, or fault events."""

    def __init__(self, config: FsmConfig | None = None) -> None:
        self._config = config or FsmConfig()
        self._config.validate()
        self._state = FsmState.NARRATIVE
        self._parts: list[str] = []
        self._parts_len = 0
        self._frame_byte_start = 0
        self._frame_char_start = 0
        self._seen_citations: deque[CitationFrame] = deque(maxlen=256)

    @property
    def state(self) -> FsmState:
        return self._state

    @property
    def seen_citations(self) -> tuple[CitationFrame, ...]:
        return tuple(self._seen_citations)

    def feed(self, tokens: Iterable[LexToken]) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        for tok in tokens:
            self._handle_token(tok, events)
        return events

    def finalize(self) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        if self._state is not FsmState.NARRATIVE:
            raw = "".join(self._parts)
            events.append(
                ParseFaultEvent(
                    reason_code="TRUNCATED_EOF_FRAME",
                    byte_start=self._frame_byte_start,
                    byte_end=self._frame_byte_start + len(raw.encode("utf-8")),
                    char_start=self._frame_char_start,
                    char_end=self._frame_char_start + len(raw),
                    snippet=raw[:200],
                    detail=f"FSM finalized while still in {self._state.value}",
                )
            )
            self._clear_buffer()
            self._state = FsmState.NARRATIVE
        return events

    def _handle_token(self, tok: LexToken, events: list[ParsedEvent]) -> None:
        if tok.kind is LexTokenKind.LEX_FAULT:
            self._clear_buffer()
            self._state = FsmState.NARRATIVE
            code = tok.fault_code.value if tok.fault_code is not None else "MALFORMED_SYNTAX"
            events.append(
                ParseFaultEvent(
                    reason_code=code,
                    byte_start=tok.byte_start,
                    byte_end=tok.byte_end,
                    char_start=tok.char_start,
                    char_end=tok.char_end,
                    snippet=tok.text[:200],
                    detail=tok.detail,
                )
            )
            return

        if tok.kind is LexTokenKind.TEXT:
            if tok.text:
                events.append(
                    NarrativeDelta(
                        text=tok.text,
                        byte_start=tok.byte_start,
                        byte_end=tok.byte_end,
                        char_start=tok.char_start,
                        char_end=tok.char_end,
                    )
                )
            return

        if tok.kind is LexTokenKind.CITE_OPEN:
            self._abort_if_open(tok, events)
            self._state = FsmState.COLLECTING_CITE
            self._frame_byte_start = tok.byte_start
            self._frame_char_start = tok.char_start
            self._clear_buffer()
            return

        if tok.kind is LexTokenKind.CITE_BODY:
            if self._state is FsmState.COLLECTING_CITE:
                self._parts.append(tok.text)
                self._parts_len += len(tok.text)
            return

        if tok.kind is LexTokenKind.CITE_CLOSE:
            if self._state is not FsmState.COLLECTING_CITE:
                events.append(
                    ParseFaultEvent(
                        reason_code="MALFORMED_SYNTAX",
                        byte_start=tok.byte_start,
                        byte_end=tok.byte_end,
                        char_start=tok.char_start,
                        char_end=tok.char_end,
                        snippet=tok.text,
                        detail="unexpected CITE_CLOSE outside citation state",
                    )
                )
                return
            body = "".join(self._parts)
            self._clear_buffer()
            self._state = FsmState.NARRATIVE
            events.append(self._parse_citation(body, tok.byte_end, tok.char_end))
            return

        if tok.kind is LexTokenKind.ADJUST_OPEN:
            self._abort_if_open(tok, events)
            self._state = FsmState.COLLECTING_ADJUST
            self._frame_byte_start = tok.byte_start
            self._frame_char_start = tok.char_start
            self._clear_buffer()
            return

        if tok.kind is LexTokenKind.ADJUST_BODY:
            if self._state is FsmState.COLLECTING_ADJUST:
                self._parts.append(tok.text)
                self._parts_len += len(tok.text)
            return

        if tok.kind is LexTokenKind.ADJUST_CLOSE:
            if self._state is not FsmState.COLLECTING_ADJUST:
                events.append(
                    ParseFaultEvent(
                        reason_code="MALFORMED_SYNTAX",
                        byte_start=tok.byte_start,
                        byte_end=tok.byte_end,
                        char_start=tok.char_start,
                        char_end=tok.char_end,
                        snippet=tok.text,
                        detail="unexpected ADJUST_CLOSE outside adjustment state",
                    )
                )
                return
            body = "".join(self._parts)
            self._clear_buffer()
            self._state = FsmState.NARRATIVE
            events.append(self._parse_adjustment(body, tok.byte_end, tok.char_end))

    def _abort_if_open(self, tok: LexToken, events: list[ParsedEvent]) -> None:
        if self._state is FsmState.NARRATIVE:
            return
        raw = "".join(self._parts)
        events.append(
            ParseFaultEvent(
                reason_code="UNCLOSED_FRAME",
                byte_start=self._frame_byte_start,
                byte_end=tok.byte_start,
                char_start=self._frame_char_start,
                char_end=tok.char_start,
                snippet=raw[:200],
                detail=f"unclosed {self._state.value} interrupted by {tok.kind.value}",
            )
        )
        self._clear_buffer()
        self._state = FsmState.NARRATIVE

    def _parse_citation(self, body: str, byte_end: int, char_end: int) -> ParsedEvent:
        pipe_idx = self._find_unescaped_pipe(body)
        if pipe_idx < 0:
            return self._fault("MALFORMED_SYNTAX", byte_end, char_end, body, "citation missing '|' clause delimiter")
        header = body[:pipe_idx].strip()
        clause = _unescape_cite_clause(body[pipe_idx + 1 :]).strip()
        if "#" not in header:
            return self._fault("MALFORMED_SYNTAX", byte_end, char_end, body, "citation header missing '#' revision")
        doc_id, revision = header.split("#", 1)
        doc_id = doc_id.strip()
        revision = revision.strip()
        if not _DOC_ID_RE.fullmatch(doc_id) or not _REVISION_RE.fullmatch(revision) or not clause:
            return self._fault(
                "MALFORMED_SYNTAX",
                byte_end,
                char_end,
                body,
                f"invalid citation fields doc_id={doc_id!r}, revision={revision!r}",
            )
        frame = CitationFrame(
            doc_id=doc_id,
            revision=revision,
            clause_ref=clause,
            byte_start=self._frame_byte_start,
            byte_end=byte_end,
            char_start=self._frame_char_start,
            char_end=char_end,
        )
        self._seen_citations.append(frame)
        return frame

    def _parse_adjustment(self, body: str, byte_end: int, char_end: int) -> ParsedEvent:
        stripped = body.strip()
        if not stripped:
            return self._fault("MALFORMED_SYNTAX", byte_end, char_end, body, "empty adjustment JSON body")
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return self._fault(
                "MALFORMED_SYNTAX",
                byte_end,
                char_end,
                stripped,
                f"invalid adjustment JSON: {exc.msg}",
            )
        if not isinstance(payload, dict):
            return self._fault("MALFORMED_SYNTAX", byte_end, char_end, stripped, "adjustment JSON must be an object")
        depth = _json_depth(payload)
        if depth > self._config.max_nesting_depth:
            return self._fault(
                "EXCESSIVE_NESTING",
                byte_end,
                char_end,
                stripped,
                f"adjustment JSON nesting depth {depth} exceeds max {self._config.max_nesting_depth}",
            )

        try:
            unit = str(payload["unit"]).strip()
            param = str(payload["param"]).strip()
            idempotency_key = str(payload["idempotency_key"]).strip()
            if not unit or not param or not idempotency_key:
                raise ValueError("unit, param, and idempotency_key must be non-empty strings")
            delta_pct = parse_numeric_value(payload["delta_pct"], "delta_pct")
            furnace_temp_c = parse_numeric_value(payload["furnace_temp_c"], "furnace_temp_c")
            target_o2_pct = parse_numeric_value(payload["target_o2_pct"], "target_o2_pct")
            grate_speed_hz = (
                parse_numeric_value(payload["grate_speed_hz"], "grate_speed_hz")
                if payload.get("grate_speed_hz") is not None
                else None
            )
            bed_height_mm = (
                parse_numeric_value(payload["bed_height_mm"], "bed_height_mm")
                if payload.get("bed_height_mm") is not None
                else None
            )
            raw_cites = payload.get("ref_cites")
            if not isinstance(raw_cites, list) or not raw_cites:
                raise ValueError("ref_cites must be a non-empty list of 'DOC#REV' keys")
            ref_cites: list[str] = []
            for cite in raw_cites:
                if not isinstance(cite, str) or "#" not in cite:
                    raise ValueError(f"invalid ref_cites entry: {cite!r}")
                d_id, rev = cite.split("#", 1)
                if not _DOC_ID_RE.fullmatch(d_id.strip()) or not _REVISION_RE.fullmatch(rev.strip()):
                    raise ValueError(f"invalid ref_cites entry format: {cite!r}")
                ref_cites.append(f"{d_id.strip()}#{rev.strip()}")
            remark = str(payload.get("remark", ""))
        except (KeyError, ValueError, TypeError) as exc:
            return self._fault("MALFORMED_SYNTAX", byte_end, char_end, stripped, str(exc))

        return AdjustmentFrame(
            unit=unit,
            param=param,
            delta_pct=delta_pct,
            furnace_temp_c=furnace_temp_c,
            target_o2_pct=target_o2_pct,
            grate_speed_hz=grate_speed_hz,
            bed_height_mm=bed_height_mm,
            ref_cites=tuple(ref_cites),
            idempotency_key=idempotency_key,
            remark=remark,
            byte_start=self._frame_byte_start,
            byte_end=byte_end,
            char_start=self._frame_char_start,
            char_end=char_end,
            raw_snippet=stripped[:200],
        )

    def _fault(
        self,
        code: str,
        byte_end: int,
        char_end: int,
        snippet: str,
        detail: str,
    ) -> ParseFaultEvent:
        return ParseFaultEvent(
            reason_code=code,
            byte_start=self._frame_byte_start,
            byte_end=byte_end,
            char_start=self._frame_char_start,
            char_end=char_end,
            snippet=snippet[:200],
            detail=detail,
        )

    @staticmethod
    def _find_unescaped_pipe(text: str) -> int:
        escaped = False
        for idx, ch in enumerate(text):
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == "|":
                return idx
        return -1

    def _clear_buffer(self) -> None:
        self._parts.clear()
        self._parts_len = 0
