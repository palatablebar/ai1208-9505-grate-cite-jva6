from __future__ import annotations

import unittest

from grate_boiler_cite.cjk_utf8_assembler import (
    IncrementalUtf8Assembler,
    Utf8AnomalyKind,
    Utf8AssemblerConfig,
)


class TestCjkUtf8Assembler(unittest.TestCase):
    def test_split_leading_bom_stripped_without_breaking_opening_marker(self) -> None:
        raw = b"\xef\xbb\xbf[[cite:SOP-GRATE-01#2026.03|\xe7\x82\x89\xe6\x8e\x92]]"
        asm_1b = IncrementalUtf8Assembler(Utf8AssemblerConfig(strip_leading_bom=True))
        chars_1b = []
        stripped_flags = []
        for idx in range(len(raw)):
            batch = asm_1b.feed(raw[idx : idx + 1])
            chars_1b.extend(batch.chars)
            stripped_flags.append(batch.bom_stripped)
        chars_1b.extend(asm_1b.finalize().chars)

        self.assertTrue(asm_1b.bom_stripped)
        self.assertEqual(sum(1 for f in stripped_flags if f), 1)
        self.assertEqual("".join(c.char for c in chars_1b), "[[cite:SOP-GRATE-01#2026.03|炉排]]")
        self.assertEqual(chars_1b[0].byte_start, 3)
        self.assertEqual(chars_1b[0].char_offset, 0)

    def test_leading_fullwidth_punctuation_starting_with_0xef_not_corrupted(self) -> None:
        raw = "，炉温：915℃（稳定）".encode("utf-8")
        self.assertEqual(raw[0], 0xEF)
        asm = IncrementalUtf8Assembler(Utf8AssemblerConfig(strip_leading_bom=True))
        out = []
        for i in range(len(raw)):
            out.append(asm.feed(raw[i : i + 1]).text)
        out.append(asm.finalize().text)
        self.assertFalse(asm.bom_stripped)
        self.assertEqual("".join(out), "，炉温：915℃（稳定）")

    def test_cross_chunk_cjk_emoji_combining_and_invalid_continuation(self) -> None:
        text = "焚烧炉排🔥e\u0301氧量O\u2082"
        raw = text.encode("utf-8") + b"\x80" + "后续正常".encode("utf-8")

        asm_1b = IncrementalUtf8Assembler()
        chars_1b = []
        anomalies_1b = []
        for i in range(len(raw)):
            b = asm_1b.feed(raw[i : i + 1])
            chars_1b.extend(b.chars)
            anomalies_1b.extend(b.anomalies)
        fin = asm_1b.finalize()
        chars_1b.extend(fin.chars)
        anomalies_1b.extend(fin.anomalies)

        asm_all = IncrementalUtf8Assembler()
        b_all = asm_all.feed(raw)
        fin_all = asm_all.finalize()
        chars_all = list(b_all.chars) + list(fin_all.chars)
        anomalies_all = list(b_all.anomalies) + list(fin_all.anomalies)

        self.assertEqual(chars_1b, chars_all)
        self.assertEqual(anomalies_1b, anomalies_all)
        self.assertEqual(len(anomalies_1b), 1)
        self.assertEqual(anomalies_1b[0].kind, Utf8AnomalyKind.STRAY_CONTINUATION)
        decoded = "".join(c.char for c in chars_1b)
        self.assertEqual(decoded, text + "\ufffd后续正常")

        combining_chars = [c for c in chars_1b if c.char == "\u0301"]
        self.assertEqual(len(combining_chars), 1)
        self.assertTrue(combining_chars[0].is_combining)
        base_e = next(c for c in chars_1b if c.char == "e")
        self.assertEqual(combining_chars[0].grapheme_index, base_e.grapheme_index)

    def test_overlong_surrogate_and_out_of_range_bytes_detected(self) -> None:
        raw = b"\xc0\xaf\xed\xa0\x80\xf4\x90\x80\x80OK"
        asm = IncrementalUtf8Assembler()
        batch = asm.feed(raw)
        fin = asm.finalize()
        anomalies = batch.anomalies + fin.anomalies
        kinds = [a.kind for a in anomalies]
        self.assertIn(Utf8AnomalyKind.OVERLONG_SEQUENCE, kinds)
        self.assertIn(Utf8AnomalyKind.SURROGATE_CODEPOINT, kinds)
        self.assertIn(Utf8AnomalyKind.OUT_OF_RANGE, kinds)
        self.assertTrue((batch.text + fin.text).endswith("OK"))

    def test_truncated_multibyte_before_ascii_preserves_ascii_marker(self) -> None:
        raw = b"\xe7\x82[[cite:SOP-GRATE-01#2026.03|ok]]"
        asm = IncrementalUtf8Assembler()
        b1 = asm.feed(raw[:2])
        self.assertEqual(b1.pending_bytes, 2)
        b2 = asm.feed(raw[2:])
        self.assertEqual(len(b2.anomalies), 1)
        self.assertEqual(b2.anomalies[0].kind, Utf8AnomalyKind.TRUNCATED_SEQUENCE)
        self.assertEqual(b2.text, "\ufffd[[cite:SOP-GRATE-01#2026.03|ok]]")

    def test_truncated_multibyte_at_eof_flushed_on_finalize(self) -> None:
        raw = "烟温".encode("utf-8") + b"\xf0\x9f\x94"
        asm = IncrementalUtf8Assembler()
        b1 = asm.feed(raw)
        self.assertEqual(b1.text, "烟温")
        self.assertEqual(b1.pending_bytes, 3)
        fin = asm.finalize()
        self.assertEqual(fin.text, "\ufffd")
        self.assertEqual(len(fin.anomalies), 1)
        self.assertEqual(fin.anomalies[0].kind, Utf8AnomalyKind.TRUNCATED_SEQUENCE)
        self.assertEqual(asm.snapshot_offsets()["pending_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
