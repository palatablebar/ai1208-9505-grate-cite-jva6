from __future__ import annotations

import unicodedata

from grate_boiler_cite.cjk_utf8_assembler.contracts import (
    AssembledChar,
    AssemblerBatch,
    Utf8AnomalyKind,
    Utf8AssemblerConfig,
    Utf8DecodeAnomaly,
)

_UTF8_BOM = (0xEF, 0xBB, 0xBF)
_COMBINING_SPECIALS = frozenset({"\u200d", "\ufe0e", "\ufe0f"})


class IncrementalUtf8Assembler:
    """Byte-level RFC 3629 UTF-8 state machine with split BOM & grapheme offset tracking."""

    def __init__(self, config: Utf8AssemblerConfig | None = None) -> None:
        self._config = config or Utf8AssemblerConfig()
        self._config.validate()
        self._pending = bytearray()
        self._expected_len = 0
        self._pending_start_byte = 0
        self._bom_probe = bytearray()
        self._bom_resolved = not self._config.strip_leading_bom
        self._bom_stripped = False
        self._byte_offset = 0
        self._char_offset = 0
        self._grapheme_index = -1
        self._prev_was_zwj = False
        self._finalized = False

    @property
    def byte_offset(self) -> int:
        return self._byte_offset

    @property
    def char_offset(self) -> int:
        return self._char_offset

    @property
    def pending_bytes(self) -> int:
        return len(self._pending) + len(self._bom_probe)

    @property
    def bom_stripped(self) -> bool:
        return self._bom_stripped

    def reset(self) -> None:
        self._pending.clear()
        self._expected_len = 0
        self._pending_start_byte = 0
        self._bom_probe.clear()
        self._bom_resolved = not self._config.strip_leading_bom
        self._bom_stripped = False
        self._byte_offset = 0
        self._char_offset = 0
        self._grapheme_index = -1
        self._prev_was_zwj = False
        self._finalized = False

    def snapshot_offsets(self) -> dict[str, int | bool]:
        return {
            "byte_offset": self._byte_offset,
            "char_offset": self._char_offset,
            "grapheme_count": self._grapheme_index + 1,
            "pending_bytes": self.pending_bytes,
            "bom_stripped": self._bom_stripped,
        }

    def feed(self, chunk: bytes | bytearray | memoryview) -> AssemblerBatch:
        if self._finalized:
            raise RuntimeError("cannot feed bytes into a finalized IncrementalUtf8Assembler")
        view = memoryview(chunk)
        out_chars: list[AssembledChar] = []
        out_anomalies: list[Utf8DecodeAnomaly] = []
        bom_just_stripped = False

        for raw_byte in view:
            pos = self._byte_offset
            self._byte_offset += 1
            if not self._bom_resolved:
                expected_bom_byte = _UTF8_BOM[len(self._bom_probe)]
                if raw_byte == expected_bom_byte:
                    self._bom_probe.append(raw_byte)
                    if len(self._bom_probe) == 3:
                        self._bom_probe.clear()
                        self._bom_resolved = True
                        self._bom_stripped = True
                        bom_just_stripped = True
                    continue
                self._bom_resolved = True
                replay_start = pos - len(self._bom_probe)
                replayed = bytes(self._bom_probe)
                self._bom_probe.clear()
                for offset_idx, prev_byte in enumerate(replayed):
                    self._consume_byte(prev_byte, replay_start + offset_idx, out_chars, out_anomalies)
            self._consume_byte(raw_byte, pos, out_chars, out_anomalies)

        text = "".join(item.char for item in out_chars)
        return AssemblerBatch(
            text=text,
            chars=tuple(out_chars),
            anomalies=tuple(out_anomalies),
            bom_stripped=bom_just_stripped,
            bytes_consumed=len(view),
            pending_bytes=self.pending_bytes,
        )

    def finalize(self) -> AssemblerBatch:
        if self._finalized:
            return AssemblerBatch(
                text="",
                chars=(),
                anomalies=(),
                bom_stripped=False,
                bytes_consumed=0,
                pending_bytes=0,
            )
        self._finalized = True
        out_chars: list[AssembledChar] = []
        out_anomalies: list[Utf8DecodeAnomaly] = []

        if not self._bom_resolved:
            self._bom_resolved = True
            replay_start = self._byte_offset - len(self._bom_probe)
            replayed = bytes(self._bom_probe)
            self._bom_probe.clear()
            for offset_idx, prev_byte in enumerate(replayed):
                self._consume_byte(prev_byte, replay_start + offset_idx, out_chars, out_anomalies)

        if self._pending:
            self._emit_anomaly(
                kind=Utf8AnomalyKind.TRUNCATED_SEQUENCE,
                byte_start=self._pending_start_byte,
                byte_end=self._byte_offset,
                raw=bytes(self._pending),
                detail=f"EOF reached with {len(self._pending)}/{self._expected_len} UTF-8 bytes",
                out_chars=out_chars,
                out_anomalies=out_anomalies,
            )
            self._pending.clear()
            self._expected_len = 0

        text = "".join(item.char for item in out_chars)
        return AssemblerBatch(
            text=text,
            chars=tuple(out_chars),
            anomalies=tuple(out_anomalies),
            bom_stripped=False,
            bytes_consumed=0,
            pending_bytes=0,
        )

    def _consume_byte(
        self,
        byte_val: int,
        byte_pos: int,
        out_chars: list[AssembledChar],
        out_anomalies: list[Utf8DecodeAnomaly],
    ) -> None:
        if self._expected_len == 0:
            self._start_sequence(byte_val, byte_pos, out_chars, out_anomalies)
            return

        validity = self._validate_continuation(byte_val)
        if validity is None:
            self._pending.append(byte_val)
            if len(self._pending) == self._expected_len:
                codepoint = self._decode_pending()
                self._emit_char(
                    chr(codepoint),
                    self._pending_start_byte,
                    byte_pos + 1,
                    out_chars,
                )
                self._pending.clear()
                self._expected_len = 0
            return

        kind, consume_current, detail = validity
        if consume_current:
            self._pending.append(byte_val)
            self._emit_anomaly(
                kind=kind,
                byte_start=self._pending_start_byte,
                byte_end=byte_pos + 1,
                raw=bytes(self._pending),
                detail=detail,
                out_chars=out_chars,
                out_anomalies=out_anomalies,
            )
            self._pending.clear()
            self._expected_len = 0
            return

        self._emit_anomaly(
            kind=kind,
            byte_start=self._pending_start_byte,
            byte_end=byte_pos,
            raw=bytes(self._pending),
            detail=detail,
            out_chars=out_chars,
            out_anomalies=out_anomalies,
        )
        self._pending.clear()
        self._expected_len = 0
        self._start_sequence(byte_val, byte_pos, out_chars, out_anomalies)

    def _start_sequence(
        self,
        byte_val: int,
        byte_pos: int,
        out_chars: list[AssembledChar],
        out_anomalies: list[Utf8DecodeAnomaly],
    ) -> None:
        if byte_val <= 0x7F:
            self._emit_char(chr(byte_val), byte_pos, byte_pos + 1, out_chars)
            return
        if 0xC2 <= byte_val <= 0xDF:
            self._pending.append(byte_val)
            self._expected_len = 2
            self._pending_start_byte = byte_pos
            return
        if 0xE0 <= byte_val <= 0xEF:
            self._pending.append(byte_val)
            self._expected_len = 3
            self._pending_start_byte = byte_pos
            return
        if 0xF0 <= byte_val <= 0xF4:
            self._pending.append(byte_val)
            self._expected_len = 4
            self._pending_start_byte = byte_pos
            return
        if 0x80 <= byte_val <= 0xBF:
            kind = Utf8AnomalyKind.STRAY_CONTINUATION
            detail = f"unexpected continuation byte 0x{byte_val:02x}"
        elif byte_val in (0xC0, 0xC1):
            kind = Utf8AnomalyKind.OVERLONG_SEQUENCE
            detail = f"overlong 2-byte lead 0x{byte_val:02x}"
        else:
            kind = Utf8AnomalyKind.OUT_OF_RANGE if byte_val <= 0xF7 else Utf8AnomalyKind.INVALID_LEAD_BYTE
            detail = f"invalid UTF-8 lead byte 0x{byte_val:02x}"
        self._emit_anomaly(
            kind=kind,
            byte_start=byte_pos,
            byte_end=byte_pos + 1,
            raw=bytes((byte_val,)),
            detail=detail,
            out_chars=out_chars,
            out_anomalies=out_anomalies,
        )

    def _validate_continuation(self, byte_val: int) -> tuple[Utf8AnomalyKind, bool, str] | None:
        if not (0x80 <= byte_val <= 0xBF):
            return (
                Utf8AnomalyKind.TRUNCATED_SEQUENCE,
                False,
                f"expected continuation byte, got 0x{byte_val:02x}",
            )
        if len(self._pending) == 1:
            lead = self._pending[0]
            if lead == 0xE0 and byte_val < 0xA0:
                return (
                    Utf8AnomalyKind.OVERLONG_SEQUENCE,
                    True,
                    f"overlong 3-byte sequence 0xe0 0x{byte_val:02x}",
                )
            if lead == 0xED and byte_val >= 0xA0:
                return (
                    Utf8AnomalyKind.SURROGATE_CODEPOINT,
                    True,
                    f"UTF-16 surrogate pair byte 0xed 0x{byte_val:02x}",
                )
            if lead == 0xF0 and byte_val < 0x90:
                return (
                    Utf8AnomalyKind.OVERLONG_SEQUENCE,
                    True,
                    f"overlong 4-byte sequence 0xf0 0x{byte_val:02x}",
                )
            if lead == 0xF4 and byte_val > 0x8F:
                return (
                    Utf8AnomalyKind.OUT_OF_RANGE,
                    True,
                    f"codepoint above U+10FFFF: 0xf4 0x{byte_val:02x}",
                )
        return None

    def _decode_pending(self) -> int:
        length = len(self._pending)
        if length == 2:
            return ((self._pending[0] & 0x1F) << 6) | (self._pending[1] & 0x3F)
        if length == 3:
            return (
                ((self._pending[0] & 0x0F) << 12)
                | ((self._pending[1] & 0x3F) << 6)
                | (self._pending[2] & 0x3F)
            )
        return (
            ((self._pending[0] & 0x07) << 18)
            | ((self._pending[1] & 0x3F) << 12)
            | ((self._pending[2] & 0x3F) << 6)
            | (self._pending[3] & 0x3F)
        )

    def _emit_char(
        self,
        ch: str,
        byte_start: int,
        byte_end: int,
        out_chars: list[AssembledChar],
    ) -> None:
        is_comb = (
            unicodedata.combining(ch) > 0
            or unicodedata.category(ch) in {"Mn", "Mc"}
            or ch in _COMBINING_SPECIALS
            or self._prev_was_zwj
        )
        if self._grapheme_index < 0 or not is_comb:
            self._grapheme_index += 1
        self._prev_was_zwj = ch == "\u200d"
        out_chars.append(
            AssembledChar(
                char=ch,
                byte_start=byte_start,
                byte_end=byte_end,
                char_offset=self._char_offset,
                is_combining=is_comb,
                grapheme_index=self._grapheme_index,
            )
        )
        self._char_offset += 1

    def _emit_anomaly(
        self,
        *,
        kind: Utf8AnomalyKind,
        byte_start: int,
        byte_end: int,
        raw: bytes,
        detail: str,
        out_chars: list[AssembledChar],
        out_anomalies: list[Utf8DecodeAnomaly],
    ) -> None:
        anomaly = Utf8DecodeAnomaly(
            kind=kind,
            byte_start=byte_start,
            byte_end=byte_end,
            char_offset=self._char_offset,
            raw_hex=raw.hex(),
            detail=detail,
        )
        out_anomalies.append(anomaly)
        self._emit_char(self._config.replacement_char, byte_start, byte_end, out_chars)
