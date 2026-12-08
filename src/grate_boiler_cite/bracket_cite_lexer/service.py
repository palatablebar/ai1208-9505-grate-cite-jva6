from __future__ import annotations

from typing import Iterable

from grate_boiler_cite.bracket_cite_lexer.contracts import (
    LexFaultCode,
    LexState,
    LexToken,
    LexTokenKind,
    LexerConfig,
)
from grate_boiler_cite.cjk_utf8_assembler.contracts import AssembledChar

_CITE_PREFIX = "[[cite:"
_ADJUST_PREFIX = "<<adjust"
_ADJUST_DELIMITERS = frozenset({" ", "\t", "\n", "\r", "{"})
_NARRATIVE_ESCAPABLES = frozenset({"[", "<", "\\"})
_CITE_ESCAPABLES = frozenset({"[", "]", "\\"})


def coalesce_tokens(tokens: Iterable[LexToken]) -> list[LexToken]:
    """Merge contiguous TEXT / CITE_BODY / ADJUST_BODY tokens into canonical spans."""
    mergeable = {LexTokenKind.TEXT, LexTokenKind.CITE_BODY, LexTokenKind.ADJUST_BODY}
    merged: list[LexToken] = []
    for tok in tokens:
        if (
            merged
            and tok.kind in mergeable
            and merged[-1].kind == tok.kind
            and merged[-1].fault_code is None
            and tok.fault_code is None
            and merged[-1].byte_end == tok.byte_start
            and merged[-1].char_end == tok.char_start
        ):
            prev = merged[-1]
            merged[-1] = LexToken(
                kind=prev.kind,
                text=prev.text + tok.text,
                byte_start=prev.byte_start,
                byte_end=tok.byte_end,
                char_start=prev.char_start,
                char_end=tok.char_end,
            )
        else:
            merged.append(tok)
    return merged


class BracketCiteLexer:
    """Chunk-invariant incremental lexer for narrative + [[cite:...]] + <<adjust {...}>> streams."""

    def __init__(self, config: LexerConfig | None = None) -> None:
        self._config = config or LexerConfig()
        self._config.validate()
        self._state = LexState.NARRATIVE
        self._text_buf: list[tuple[str, int, int, int, int]] = []
        self._probe: list[AssembledChar] = []
        self._escape_char: AssembledChar | None = None

        self._body_buf: list[AssembledChar] = []
        self._frame_start_byte = 0
        self._frame_start_char = 0
        self._frame_char_count = 0
        self._frame_snippet: list[str] = []

        self._cite_escape_char: AssembledChar | None = None
        self._cite_pending_rbracket: AssembledChar | None = None
        self._cite_nested_depth = 0
        self._cite_interrupt_probe: list[AssembledChar] = []

        self._adj_in_string = False
        self._adj_str_escape = False
        self._adj_json_depth = 0
        self._adj_pending_gt: AssembledChar | None = None
        self._adj_interrupt_probe: list[AssembledChar] = []

        self._resync_prev_char = ""
        self._resync_probe: list[AssembledChar] = []
        self._finalized = False

    @property
    def state(self) -> LexState:
        return self._state

    def feed(self, chars: Iterable[AssembledChar]) -> list[LexToken]:
        if self._finalized:
            raise RuntimeError("cannot feed characters into a finalized BracketCiteLexer")
        tokens: list[LexToken] = []
        for ac in chars:
            self._step(ac, tokens)
        if self._state is LexState.NARRATIVE and self._text_buf:
            self._flush_text(tokens)
        return tokens

    def finalize(self) -> list[LexToken]:
        if self._finalized:
            return []
        self._finalized = True
        tokens: list[LexToken] = []
        if self._state is LexState.NARRATIVE:
            if self._escape_char is not None:
                self._append_text_char(self._escape_char)
                self._escape_char = None
            if self._probe:
                for item in self._probe:
                    self._append_text_char(item)
                self._probe.clear()
            self._flush_text(tokens)
            return tokens

        if self._state is LexState.IN_CITE:
            last_byte, last_char = self._current_tail_pos()
            tokens.append(
                LexToken(
                    kind=LexTokenKind.LEX_FAULT,
                    text="".join(self._frame_snippet)[:200],
                    byte_start=self._frame_start_byte,
                    byte_end=last_byte,
                    char_start=self._frame_start_char,
                    char_end=last_char,
                    fault_code=LexFaultCode.TRUNCATED_EOF_FRAME,
                    detail="EOF reached before closing ']]' of citation block",
                )
            )
            self._reset_frame_state()
            self._state = LexState.NARRATIVE
            return tokens

        if self._state is LexState.IN_ADJUST:
            last_byte, last_char = self._current_tail_pos()
            reason = (
                "EOF reached inside unclosed JSON string in adjustment block"
                if self._adj_in_string
                else "EOF reached before closing '>>' of adjustment block"
            )
            tokens.append(
                LexToken(
                    kind=LexTokenKind.LEX_FAULT,
                    text="".join(self._frame_snippet)[:200],
                    byte_start=self._frame_start_byte,
                    byte_end=last_byte,
                    char_start=self._frame_start_char,
                    char_end=last_char,
                    fault_code=LexFaultCode.TRUNCATED_EOF_FRAME,
                    detail=reason,
                )
            )
            self._reset_frame_state()
            self._state = LexState.NARRATIVE
            return tokens

        self._resync_probe.clear()
        self._resync_prev_char = ""
        self._state = LexState.NARRATIVE
        return tokens

    def _step(self, ac: AssembledChar, tokens: list[LexToken]) -> None:
        if self._state is LexState.NARRATIVE:
            self._step_narrative(ac, tokens)
        elif self._state is LexState.IN_CITE:
            self._step_cite(ac, tokens)
        elif self._state is LexState.IN_ADJUST:
            self._step_adjust(ac, tokens)
        else:
            self._step_resync(ac, tokens)

    def _append_text_char(self, ac: AssembledChar) -> None:
        self._text_buf.append((ac.char, ac.byte_start, ac.byte_end, ac.char_offset, ac.char_offset + 1))

    def _step_narrative(self, ac: AssembledChar, tokens: list[LexToken]) -> None:
        if self._escape_char is not None:
            prev_esc = self._escape_char
            self._escape_char = None
            if ac.char in _NARRATIVE_ESCAPABLES:
                self._text_buf.append(
                    (ac.char, prev_esc.byte_start, ac.byte_end, prev_esc.char_offset, ac.char_offset + 1)
                )
                return
            self._append_text_char(prev_esc)
            self._step_narrative(ac, tokens)
            return

        if not self._probe:
            if ac.char == "\\":
                self._escape_char = ac
                return
            if ac.char in ("[", "<"):
                self._probe.append(ac)
                return
            self._append_text_char(ac)
            return

        self._probe.append(ac)
        self._resolve_narrative_probe(tokens)

    def _resolve_narrative_probe(self, tokens: list[LexToken]) -> None:
        while self._probe:
            candidate = "".join(item.char for item in self._probe)
            first = candidate[0]
            if first == "[":
                if candidate == _CITE_PREFIX:
                    self._flush_text(tokens)
                    self._enter_cite(self._probe, tokens)
                    self._probe.clear()
                    return
                if _CITE_PREFIX.startswith(candidate):
                    return
            elif first == "<":
                if len(candidate) <= len(_ADJUST_PREFIX):
                    if _ADJUST_PREFIX.startswith(candidate):
                        return
                elif candidate.startswith(_ADJUST_PREFIX) and candidate[len(_ADJUST_PREFIX)] in _ADJUST_DELIMITERS:
                    self._flush_text(tokens)
                    opener = self._probe[: len(_ADJUST_PREFIX)]
                    trigger = self._probe[len(_ADJUST_PREFIX)]
                    self._probe.clear()
                    self._enter_adjust(opener, tokens)
                    self._step_adjust(trigger, tokens)
                    return

            shifted = self._probe.pop(0)
            if shifted.char == "\\" and not self._probe:
                self._escape_char = shifted
                return
            self._append_text_char(shifted)
            if self._probe and self._probe[0].char == "\\":
                esc = self._probe.pop(0)
                rest = list(self._probe)
                self._probe.clear()
                self._escape_char = esc
                for item in rest:
                    self._step(item, tokens)
                return

    def _enter_cite(self, opener: list[AssembledChar], tokens: list[LexToken]) -> None:
        self._state = LexState.IN_CITE
        self._reset_frame_state()
        self._frame_start_byte = opener[0].byte_start
        self._frame_start_char = opener[0].char_offset
        self._frame_snippet = [_CITE_PREFIX]
        tokens.append(
            LexToken(
                kind=LexTokenKind.CITE_OPEN,
                text=_CITE_PREFIX,
                byte_start=opener[0].byte_start,
                byte_end=opener[-1].byte_end,
                char_start=opener[0].char_offset,
                char_end=opener[-1].char_offset + 1,
            )
        )

    def _enter_adjust(self, opener: list[AssembledChar], tokens: list[LexToken]) -> None:
        self._state = LexState.IN_ADJUST
        self._reset_frame_state()
        self._frame_start_byte = opener[0].byte_start
        self._frame_start_char = opener[0].char_offset
        self._frame_snippet = [_ADJUST_PREFIX]
        tokens.append(
            LexToken(
                kind=LexTokenKind.ADJUST_OPEN,
                text=_ADJUST_PREFIX,
                byte_start=opener[0].byte_start,
                byte_end=opener[-1].byte_end,
                char_start=opener[0].char_offset,
                char_end=opener[-1].char_offset + 1,
            )
        )

    def _step_cite(self, ac: AssembledChar, tokens: list[LexToken], *, replaying: bool = False) -> None:
        if not replaying:
            self._frame_char_count += 1
            if len(self._frame_snippet) < 220:
                self._frame_snippet.append(ac.char)
            if self._frame_char_count > self._config.max_frame_chars:
                self._emit_frame_fault(
                    LexFaultCode.FRAME_TOO_LARGE,
                    ac.byte_end,
                    ac.char_offset + 1,
                    f"citation block exceeded max_frame_chars={self._config.max_frame_chars}",
                    LexState.RESYNC_CITE,
                    tokens,
                )
                return

        if self._cite_interrupt_probe:
            self._cite_interrupt_probe.append(ac)
            if self._check_cite_interrupt(tokens):
                return
            return

        if self._cite_escape_char is not None:
            prev_esc = self._cite_escape_char
            self._cite_escape_char = None
            if ac.char in _CITE_ESCAPABLES:
                self._body_buf.append(prev_esc)
                self._body_buf.append(ac)
                return
            self._body_buf.append(prev_esc)

        if self._cite_pending_rbracket is not None:
            prev_rb = self._cite_pending_rbracket
            self._cite_pending_rbracket = None
            if ac.char == "]" and self._cite_nested_depth == 0:
                self._flush_body(LexTokenKind.CITE_BODY, tokens)
                tokens.append(
                    LexToken(
                        kind=LexTokenKind.CITE_CLOSE,
                        text="]]",
                        byte_start=prev_rb.byte_start,
                        byte_end=ac.byte_end,
                        char_start=prev_rb.char_offset,
                        char_end=ac.char_offset + 1,
                    )
                )
                self._reset_frame_state()
                self._state = LexState.NARRATIVE
                return
            self._body_buf.append(prev_rb)
            if self._cite_nested_depth > 0:
                self._cite_nested_depth -= 1

        if ac.char == "\\":
            self._cite_escape_char = ac
            return
        if ac.char == "<":
            self._cite_interrupt_probe.append(ac)
            return
        if ac.char == "[":
            self._cite_nested_depth += 1
            if self._cite_nested_depth > self._config.max_nesting_depth:
                self._emit_frame_fault(
                    LexFaultCode.EXCESSIVE_NESTING,
                    ac.byte_end,
                    ac.char_offset + 1,
                    f"citation nesting depth {self._cite_nested_depth} exceeded limit {self._config.max_nesting_depth}",
                    LexState.RESYNC_CITE,
                    tokens,
                )
                return
            self._body_buf.append(ac)
            return
        if ac.char == "]":
            if self._cite_nested_depth == 0:
                self._cite_pending_rbracket = ac
            else:
                self._cite_nested_depth -= 1
                self._body_buf.append(ac)
            return
        self._body_buf.append(ac)

    def _check_cite_interrupt(self, tokens: list[LexToken]) -> bool:
        candidate = "".join(item.char for item in self._cite_interrupt_probe)
        if len(candidate) <= len(_ADJUST_PREFIX) and _ADJUST_PREFIX.startswith(candidate):
            return True
        if (
            len(candidate) == len(_ADJUST_PREFIX) + 1
            and candidate.startswith(_ADJUST_PREFIX)
            and candidate[len(_ADJUST_PREFIX)] in _ADJUST_DELIMITERS
        ):
            opener = self._cite_interrupt_probe[: len(_ADJUST_PREFIX)]
            trigger = self._cite_interrupt_probe[len(_ADJUST_PREFIX)]
            self._cite_interrupt_probe.clear()
            self._emit_frame_fault(
                LexFaultCode.UNCLOSED_FRAME,
                opener[0].byte_start,
                opener[0].char_offset,
                "unclosed citation block interrupted by adjustment opener",
                LexState.NARRATIVE,
                tokens,
            )
            self._enter_adjust(opener, tokens)
            self._step_adjust(trigger, tokens)
            return True

        buffered = list(self._cite_interrupt_probe)
        self._cite_interrupt_probe.clear()
        self._body_buf.append(buffered[0])
        for item in buffered[1:]:
            self._step_cite(item, tokens, replaying=True)
            if self._state is not LexState.IN_CITE:
                return True
        return False

    def _step_adjust(self, ac: AssembledChar, tokens: list[LexToken], *, replaying: bool = False) -> None:
        if not replaying:
            self._frame_char_count += 1
            if len(self._frame_snippet) < 220:
                self._frame_snippet.append(ac.char)
            if self._frame_char_count > self._config.max_frame_chars:
                self._emit_frame_fault(
                    LexFaultCode.FRAME_TOO_LARGE,
                    ac.byte_end,
                    ac.char_offset + 1,
                    f"adjustment block exceeded max_frame_chars={self._config.max_frame_chars}",
                    LexState.RESYNC_ADJUST,
                    tokens,
                )
                return

        if self._adj_in_string:
            self._body_buf.append(ac)
            if self._adj_str_escape:
                self._adj_str_escape = False
                return
            if ac.char == "\\":
                self._adj_str_escape = True
                return
            if ac.char == '"':
                self._adj_in_string = False
            return

        if self._adj_interrupt_probe:
            self._adj_interrupt_probe.append(ac)
            self._check_adjust_interrupt(tokens)
            return

        if self._adj_pending_gt is not None:
            prev_gt = self._adj_pending_gt
            self._adj_pending_gt = None
            if ac.char == ">":
                self._flush_body(LexTokenKind.ADJUST_BODY, tokens)
                tokens.append(
                    LexToken(
                        kind=LexTokenKind.ADJUST_CLOSE,
                        text=">>",
                        byte_start=prev_gt.byte_start,
                        byte_end=ac.byte_end,
                        char_start=prev_gt.char_offset,
                        char_end=ac.char_offset + 1,
                    )
                )
                self._reset_frame_state()
                self._state = LexState.NARRATIVE
                return
            self._body_buf.append(prev_gt)

        if ac.char == '"':
            self._adj_in_string = True
            self._body_buf.append(ac)
            return
        if ac.char == ">":
            self._adj_pending_gt = ac
            return
        if ac.char == "<":
            self._adj_interrupt_probe.append(ac)
            return
        if ac.char in ("{", "["):
            self._adj_json_depth += 1
            if self._adj_json_depth > self._config.max_nesting_depth:
                self._emit_frame_fault(
                    LexFaultCode.EXCESSIVE_NESTING,
                    ac.byte_end,
                    ac.char_offset + 1,
                    f"adjustment JSON nesting depth {self._adj_json_depth} exceeded limit {self._config.max_nesting_depth}",
                    LexState.RESYNC_ADJUST,
                    tokens,
                )
                return
            self._body_buf.append(ac)
            return
        if ac.char in ("}", "]"):
            self._adj_json_depth = max(0, self._adj_json_depth - 1)
            self._body_buf.append(ac)
            return
        self._body_buf.append(ac)

    def _check_adjust_interrupt(self, tokens: list[LexToken]) -> None:
        candidate = "".join(item.char for item in self._adj_interrupt_probe)
        if len(candidate) <= len(_ADJUST_PREFIX) and _ADJUST_PREFIX.startswith(candidate):
            return
        if (
            len(candidate) == len(_ADJUST_PREFIX) + 1
            and candidate.startswith(_ADJUST_PREFIX)
            and candidate[len(_ADJUST_PREFIX)] in _ADJUST_DELIMITERS
        ):
            opener = self._adj_interrupt_probe[: len(_ADJUST_PREFIX)]
            trigger = self._adj_interrupt_probe[len(_ADJUST_PREFIX)]
            self._adj_interrupt_probe.clear()
            self._emit_frame_fault(
                LexFaultCode.UNCLOSED_FRAME,
                opener[0].byte_start,
                opener[0].char_offset,
                "unclosed adjustment block interrupted by new adjustment opener",
                LexState.NARRATIVE,
                tokens,
            )
            self._enter_adjust(opener, tokens)
            self._step_adjust(trigger, tokens)
            return

        buffered = list(self._adj_interrupt_probe)
        self._adj_interrupt_probe.clear()
        self._body_buf.append(buffered[0])
        for item in buffered[1:]:
            self._step_adjust(item, tokens, replaying=True)
            if self._state is not LexState.IN_ADJUST:
                return

    def _step_resync(self, ac: AssembledChar, tokens: list[LexToken]) -> None:
        if ac.char == "\n":
            self._resync_probe.clear()
            self._resync_prev_char = ""
            self._state = LexState.NARRATIVE
            self._append_text_char(ac)
            return

        if self._resync_probe or ac.char in ("[", "<"):
            self._resync_probe.append(ac)
            cand = "".join(item.char for item in self._resync_probe)
            if cand == _CITE_PREFIX:
                opener = list(self._resync_probe)
                self._resync_probe.clear()
                self._resync_prev_char = ""
                self._enter_cite(opener, tokens)
                return
            if (
                len(cand) == len(_ADJUST_PREFIX) + 1
                and cand.startswith(_ADJUST_PREFIX)
                and cand[len(_ADJUST_PREFIX)] in _ADJUST_DELIMITERS
            ):
                opener = self._resync_probe[: len(_ADJUST_PREFIX)]
                trigger = self._resync_probe[len(_ADJUST_PREFIX)]
                self._resync_probe.clear()
                self._resync_prev_char = ""
                self._enter_adjust(opener, tokens)
                self._step_adjust(trigger, tokens)
                return
            if _CITE_PREFIX.startswith(cand) or (
                len(cand) <= len(_ADJUST_PREFIX) and _ADJUST_PREFIX.startswith(cand)
            ):
                return
            self._resync_probe.pop(0)
            while self._resync_probe:
                sub = "".join(item.char for item in self._resync_probe)
                if _CITE_PREFIX.startswith(sub) or _ADJUST_PREFIX.startswith(sub):
                    break
                self._resync_probe.pop(0)

        target_close = "]" if self._state is LexState.RESYNC_CITE else ">"
        if self._resync_prev_char == target_close and ac.char == target_close:
            self._resync_prev_char = ""
            self._resync_probe.clear()
            self._state = LexState.NARRATIVE
            return
        self._resync_prev_char = ac.char

    def _emit_frame_fault(
        self,
        code: LexFaultCode,
        byte_end: int,
        char_end: int,
        detail: str,
        next_state: LexState,
        tokens: list[LexToken],
    ) -> None:
        snippet = "".join(self._frame_snippet)[:200]
        tokens.append(
            LexToken(
                kind=LexTokenKind.LEX_FAULT,
                text=snippet,
                byte_start=self._frame_start_byte,
                byte_end=byte_end,
                char_start=self._frame_start_char,
                char_end=char_end,
                fault_code=code,
                detail=detail,
            )
        )
        self._reset_frame_state()
        self._state = next_state
        self._resync_prev_char = ""
        self._resync_probe.clear()

    def _flush_text(self, tokens: list[LexToken]) -> None:
        if not self._text_buf:
            return
        first = self._text_buf[0]
        last = self._text_buf[-1]
        tokens.append(
            LexToken(
                kind=LexTokenKind.TEXT,
                text="".join(item[0] for item in self._text_buf),
                byte_start=first[1],
                byte_end=last[2],
                char_start=first[3],
                char_end=last[4],
            )
        )
        self._text_buf.clear()

    def _flush_body(self, kind: LexTokenKind, tokens: list[LexToken]) -> None:
        if not self._body_buf:
            return
        first = self._body_buf[0]
        last = self._body_buf[-1]
        tokens.append(
            LexToken(
                kind=kind,
                text="".join(item.char for item in self._body_buf),
                byte_start=first.byte_start,
                byte_end=last.byte_end,
                char_start=first.char_offset,
                char_end=last.char_offset + 1,
            )
        )
        self._body_buf.clear()

    def _current_tail_pos(self) -> tuple[int, int]:
        for buf in (self._body_buf, self._cite_interrupt_probe, self._adj_interrupt_probe):
            if buf:
                return buf[-1].byte_end, buf[-1].char_offset + 1
        return self._frame_start_byte + self._frame_char_count, self._frame_start_char + self._frame_char_count

    def _reset_frame_state(self) -> None:
        self._body_buf.clear()
        self._frame_char_count = 0
        self._frame_snippet.clear()
        self._cite_escape_char = None
        self._cite_pending_rbracket = None
        self._cite_nested_depth = 0
        self._cite_interrupt_probe.clear()
        self._adj_in_string = False
        self._adj_str_escape = False
        self._adj_json_depth = 0
        self._adj_pending_gt = None
        self._adj_interrupt_probe.clear()
