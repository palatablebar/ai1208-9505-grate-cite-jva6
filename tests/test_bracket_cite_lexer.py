from __future__ import annotations

import random
import unittest

from grate_boiler_cite.bracket_cite_lexer import (
    BracketCiteLexer,
    LexFaultCode,
    LexTokenKind,
    LexerConfig,
    coalesce_tokens,
)
from grate_boiler_cite.cjk_utf8_assembler import IncrementalUtf8Assembler


def _lex_bytes(raw: bytes, chunk_sizes: list[int], config: LexerConfig | None = None):
    asm = IncrementalUtf8Assembler()
    lexer = BracketCiteLexer(config)
    tokens = []
    pos = 0
    for step in chunk_sizes:
        if pos >= len(raw):
            break
        batch = asm.feed(raw[pos : pos + step])
        tokens.extend(lexer.feed(batch.chars))
        pos += step
    if pos < len(raw):
        batch = asm.feed(raw[pos:])
        tokens.extend(lexer.feed(batch.chars))
    fin_batch = asm.finalize()
    tokens.extend(lexer.feed(fin_batch.chars))
    tokens.extend(lexer.finalize())
    return coalesce_tokens(tokens)


class TestBracketCiteLexer(unittest.TestCase):
    def test_single_byte_random_chunk_and_whole_stream_equivalence(self) -> None:
        sample = (
            b"\xef\xbb\xbf"
            + (
                "前置说明含\\[[转义与\\<<符号，"
                "[[cite:SOP-GRATE-01#2026.03|4.2 炉排[一段]稳燃]]"
                '中间文本<<adjust {"unit":"G1","param":"primary_air_damper",'
                '"delta_pct":4.5,"furnace_temp_c":"1,020.5","target_o2_pct":7.0,'
                '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"k1",'
                '"remark":"要求炉温>>850℃且带\\"引号\\""}>>尾段说明。'
            ).encode("utf-8")
        )
        rng = random.Random(101)
        rand_steps = [rng.randint(1, 17) for _ in range(len(sample))]

        tok_1b = _lex_bytes(sample, [1] * len(sample))
        tok_rand = _lex_bytes(sample, rand_steps)
        tok_whole = _lex_bytes(sample, [len(sample)])

        self.assertEqual(tok_1b, tok_whole)
        self.assertEqual(tok_rand, tok_whole)
        kinds = [t.kind for t in tok_whole]
        self.assertEqual(
            kinds,
            [
                LexTokenKind.TEXT,
                LexTokenKind.CITE_OPEN,
                LexTokenKind.CITE_BODY,
                LexTokenKind.CITE_CLOSE,
                LexTokenKind.TEXT,
                LexTokenKind.ADJUST_OPEN,
                LexTokenKind.ADJUST_BODY,
                LexTokenKind.ADJUST_CLOSE,
                LexTokenKind.TEXT,
            ],
        )

    def test_gt_pair_inside_json_string_does_not_close_adjust_block(self) -> None:
        raw = (
            '<<adjust {"unit":"G1","remark":"温度>>850℃\\\\保持","val":1}>>后文'
        ).encode("utf-8")
        tokens = _lex_bytes(raw, [1] * len(raw))
        adj_bodies = [t.text for t in tokens if t.kind is LexTokenKind.ADJUST_BODY]
        self.assertEqual(len(adj_bodies), 1)
        self.assertIn("温度>>850℃", adj_bodies[0])
        self.assertEqual(tokens[-1].kind, LexTokenKind.TEXT)
        self.assertEqual(tokens[-1].text, "后文")

    def test_overlapping_bracket_prefix_before_cite_opener(self) -> None:
        raw = "说明[[[cite:SOP-GRATE-01#2026.03|条款]]结束".encode("utf-8")
        tok_1b = _lex_bytes(raw, [1] * len(raw))
        tok_whole = _lex_bytes(raw, [len(raw)])
        self.assertEqual(tok_1b, tok_whole)
        self.assertEqual(tok_1b[0].text, "说明[")
        self.assertEqual(tok_1b[1].kind, LexTokenKind.CITE_OPEN)
        self.assertEqual(tok_1b[2].text, "SOP-GRATE-01#2026.03|条款")

    def test_excessive_nesting_in_cite_and_adjust_emits_fault_and_resyncs(self) -> None:
        raw = (
            "[[cite:SOP-GRATE-01#2026.03|[[[[[过深]]]]] "
            "[[cite:SOP-GRATE-01#2026.03|恢复条款]]"
            '<<adjust {"a":{"b":{"c":{"d":{"e":1}}}}}>>'
            '<<adjust {"unit":"G1","ok":1}>>'
        ).encode("utf-8")
        cfg = LexerConfig(max_nesting_depth=3)
        tok_1b = _lex_bytes(raw, [1] * len(raw), config=cfg)
        tok_whole = _lex_bytes(raw, [len(raw)], config=cfg)
        self.assertEqual(tok_1b, tok_whole)

        faults = [t for t in tok_1b if t.kind is LexTokenKind.LEX_FAULT]
        self.assertEqual(len(faults), 2)
        self.assertTrue(all(f.fault_code is LexFaultCode.EXCESSIVE_NESTING for f in faults))
        recovered_cites = [t.text for t in tok_1b if t.kind is LexTokenKind.CITE_BODY]
        self.assertIn("SOP-GRATE-01#2026.03|恢复条款", recovered_cites)
        recovered_adj = [t.text for t in tok_1b if t.kind is LexTokenKind.ADJUST_BODY]
        self.assertTrue(any('"unit":"G1"' in body for body in recovered_adj))

    def test_unclosed_cite_interrupted_by_adjust_emits_fault_and_parses_adjust(self) -> None:
        raw = (
            '前文[[cite:SOP-GRATE-01#2026.03|忘记闭合 <<adjust {"unit":"G1"}>>'
        ).encode("utf-8")
        tokens = _lex_bytes(raw, [1] * len(raw))
        faults = [t for t in tokens if t.kind is LexTokenKind.LEX_FAULT]
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].fault_code, LexFaultCode.UNCLOSED_FRAME)
        adj_bodies = [t.text for t in tokens if t.kind is LexTokenKind.ADJUST_BODY]
        self.assertEqual(len(adj_bodies), 1)
        self.assertIn('"unit":"G1"', adj_bodies[0])

    def test_eof_inside_unclosed_blocks_produces_truncated_fault(self) -> None:
        raw_cite = "[[cite:SOP-GRATE-01#2026.03|未完结".encode("utf-8")
        tok_cite = _lex_bytes(raw_cite, [2] * len(raw_cite))
        self.assertEqual(tok_cite[-1].kind, LexTokenKind.LEX_FAULT)
        self.assertEqual(tok_cite[-1].fault_code, LexFaultCode.TRUNCATED_EOF_FRAME)

        raw_adj = '<<adjust {"unit":"G1","remark":"未闭合引号'.encode("utf-8")
        tok_adj = _lex_bytes(raw_adj, [3] * len(raw_adj))
        self.assertEqual(tok_adj[-1].kind, LexTokenKind.LEX_FAULT)
        self.assertEqual(tok_adj[-1].fault_code, LexFaultCode.TRUNCATED_EOF_FRAME)
        self.assertIn("JSON string", tok_adj[-1].detail)


if __name__ == "__main__":
    unittest.main()
