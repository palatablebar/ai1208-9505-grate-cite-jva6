from __future__ import annotations

import unittest

from grate_boiler_cite.bracket_cite_lexer import BracketCiteLexer, LexerConfig
from grate_boiler_cite.citation_answer_fsm import (
    AdjustmentFrame,
    CitationAnswerFsm,
    CitationFrame,
    FsmConfig,
    NarrativeDelta,
    ParseFaultEvent,
    canonicalize_events,
    parse_numeric_value,
)
from grate_boiler_cite.cjk_utf8_assembler import IncrementalUtf8Assembler


def _parse_stream(raw: bytes, chunk_size: int = 1, max_depth: int = 4):
    asm = IncrementalUtf8Assembler()
    lexer = BracketCiteLexer(LexerConfig(max_nesting_depth=max_depth))
    fsm = CitationAnswerFsm(FsmConfig(max_nesting_depth=max_depth))
    events = []
    for i in range(0, len(raw), chunk_size):
        batch = asm.feed(raw[i : i + chunk_size])
        events.extend(fsm.feed(lexer.feed(batch.chars)))
    fin_batch = asm.finalize()
    events.extend(fsm.feed(lexer.feed(fin_batch.chars)))
    events.extend(fsm.feed(lexer.finalize()))
    events.extend(fsm.finalize())
    return events, fsm


class TestCitationAnswerFsm(unittest.TestCase):
    def test_parses_alternating_narrative_citation_and_adjustment_with_thousands(self) -> None:
        raw = (
            "一段炉排料层偏厚。"
            "[[cite:SOP-GRATE-01#2026.03|4.2.1 炉排推料与一次风配比]]"
            '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":"+4.5",'
            '"furnace_temp_c":"1,015.5","target_o2_pct":7.2,"grate_speed_hz":32.5,'
            '"bed_height_mm":"620.0","ref_cites":["SOP-GRATE-01#2026.03"],'
            '"idempotency_key":"adj-100","remark":"保持>>850℃"}>>完毕。'
        ).encode("utf-8")

        ev_1b, fsm_1b = _parse_stream(raw, chunk_size=1)
        ev_all, _ = _parse_stream(raw, chunk_size=len(raw))
        self.assertEqual(canonicalize_events(ev_1b), canonicalize_events(ev_all))

        cites = [e for e in ev_1b if isinstance(e, CitationFrame)]
        adjs = [e for e in ev_1b if isinstance(e, AdjustmentFrame)]
        self.assertEqual(len(cites), 1)
        self.assertEqual(cites[0].citation_key(), "SOP-GRATE-01#2026.03")
        self.assertEqual(len(fsm_1b.seen_citations), 1)
        self.assertEqual(len(adjs), 1)
        self.assertAlmostEqual(adjs[0].furnace_temp_c, 1015.5)
        self.assertAlmostEqual(adjs[0].delta_pct, 4.5)
        self.assertAlmostEqual(adjs[0].bed_height_mm or 0.0, 620.0)

    def test_excessive_nesting_unclosed_frame_and_resync_recovery(self) -> None:
        raw = (
            "[[cite:SOP-GRATE-01#2026.03|[[[[[深层嵌套]]]]] "
            '<<adjust {"unit":"G1","meta":{"l2":{"l3":{"l4":1}}}}>>'
            "[[cite:SOP-GRATE-01#2026.03|恢复后的有效条款]]"
            '<<adjust {"unit":"G1","param":"grate_speed_hz","delta_pct":1.5,'
            '"furnace_temp_c":905.0,"target_o2_pct":6.8,"grate_speed_hz":31.0,'
            '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"ok-after-fault"}>>'
        ).encode("utf-8")
        events, _ = _parse_stream(raw, chunk_size=1, max_depth=3)
        faults = [e for e in events if isinstance(e, ParseFaultEvent)]
        cites = [e for e in events if isinstance(e, CitationFrame)]
        adjs = [e for e in events if isinstance(e, AdjustmentFrame)]

        self.assertEqual(len(faults), 2)
        self.assertTrue(all(f.reason_code == "EXCESSIVE_NESTING" for f in faults))
        self.assertEqual(len(cites), 1)
        self.assertEqual(cites[0].clause_ref, "恢复后的有效条款")
        self.assertEqual(len(adjs), 1)
        self.assertEqual(adjs[0].idempotency_key, "ok-after-fault")

    def test_truncated_eof_in_cite_and_adjust_blocks_quarantined(self) -> None:
        raw_cite = "说明文本[[cite:SOP-GRATE-01#2026.03|截断条款".encode("utf-8")
        ev_c, _ = _parse_stream(raw_cite, chunk_size=3)
        narr = "".join(e.text for e in ev_c if isinstance(e, NarrativeDelta))
        faults_c = [e for e in ev_c if isinstance(e, ParseFaultEvent)]
        self.assertEqual(narr, "说明文本")
        self.assertEqual(len(faults_c), 1)
        self.assertEqual(faults_c[0].reason_code, "TRUNCATED_EOF_FRAME")

        raw_adj = '说明<<adjust {"unit":"G1","param":"primary_air_damper"'.encode("utf-8")
        ev_a, _ = _parse_stream(raw_adj, chunk_size=5)
        faults_a = [e for e in ev_a if isinstance(e, ParseFaultEvent)]
        self.assertEqual(len(faults_a), 1)
        self.assertEqual(faults_a[0].reason_code, "TRUNCATED_EOF_FRAME")

    def test_malformed_citation_syntax_emits_fault_without_halting(self) -> None:
        raw = (
            "[[cite:NO_HASH_DELIMITER|条款]]"
            "[[cite:SOP-GRATE-01#2026.03]]"
            "[[cite:SOP-GRATE-01#2026.03|正常条款]]"
        ).encode("utf-8")
        events, _ = _parse_stream(raw, chunk_size=4)
        faults = [e for e in events if isinstance(e, ParseFaultEvent)]
        cites = [e for e in events if isinstance(e, CitationFrame)]
        self.assertEqual(len(faults), 2)
        self.assertTrue(all(f.reason_code == "MALFORMED_SYNTAX" for f in faults))
        self.assertEqual(len(cites), 1)
        self.assertEqual(cites[0].clause_ref, "正常条款")

    def test_malformed_adjustment_json_and_missing_ref_cites_faulted(self) -> None:
        raw = (
            '<<adjust {"unit":"G1",bad}>>'
            '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":1,'
            '"furnace_temp_c":900,"target_o2_pct":7.0,"ref_cites":[],"idempotency_key":"k0"}>>'
        ).encode("utf-8")
        events, _ = _parse_stream(raw, chunk_size=7)
        faults = [e for e in events if isinstance(e, ParseFaultEvent)]
        self.assertEqual(len(faults), 2)
        self.assertTrue(all(f.reason_code == "MALFORMED_SYNTAX" for f in faults))

    def test_parse_numeric_value_rejects_booleans_nan_and_malformed_commas(self) -> None:
        self.assertAlmostEqual(parse_numeric_value("1,050.25", "temp"), 1050.25)
        self.assertAlmostEqual(parse_numeric_value(-4.5, "delta"), -4.5)
        for bad in (True, False, float("nan"), float("inf"), "12,34", "abc", None):
            with self.assertRaises(ValueError):
                parse_numeric_value(bad, "test_field")


if __name__ == "__main__":
    unittest.main()
