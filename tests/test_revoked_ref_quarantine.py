from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grate_boiler_cite.boiler_audit_sqlite import BoilerAuditSqliteStore
from grate_boiler_cite.revoked_ref_quarantine import (
    QuarantineReasonCode,
    QuarantineSeverity,
    RevokedRefQuarantineService,
    sanitize_snippet,
)


class TestRevokedRefQuarantine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_quarantine_")
        self.store = BoilerAuditSqliteStore(Path(self._tmp.name) / "quarantine.sqlite3")
        self.service = RevokedRefQuarantineService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_quarantine_malformed_fragment_preserves_subsequent_frames(self) -> None:
        first = self.service.quarantine_fragment(
            session_id="sess-q1",
            unit_id="G1",
            policy_version=1,
            reason_code=QuarantineReasonCode.EXCESSIVE_NESTING,
            byte_start=12,
            byte_end=48,
            char_start=6,
            snippet="[[cite:SOP-GRATE-01#2026.03|[[[[[bad]]]]]",
            detail="nesting depth exceeded",
        )
        second = self.service.quarantine_fragment(
            session_id="sess-q1",
            unit_id="G1",
            policy_version=1,
            reason_code=QuarantineReasonCode.REVOKED_SOP_REFERENCE,
            byte_start=80,
            byte_end=132,
            char_start=40,
            snippet="[[cite:SOP-GRATE-01#2024.11|revoked]]",
            detail="revoked sop cited",
        )
        self.assertEqual(first.severity, QuarantineSeverity.BLOCK)
        self.assertEqual(second.severity, QuarantineSeverity.CRITICAL)
        resync = self.service.get_resync_record("sess-q1")
        self.assertIsNotNone(resync)
        self.assertEqual(resync.resync_count, 2)
        self.assertEqual(resync.last_recovered_byte_offset, 132)

    def test_snippet_sanitization_escapes_control_bytes_and_truncates(self) -> None:
        raw = "bad\x00\x07\nline" + ("x" * 260)
        cleaned = sanitize_snippet(raw, max_len=60)
        self.assertNotIn("\x00", cleaned)
        self.assertIn("\\x00", cleaned)
        self.assertIn("\\n", cleaned)
        self.assertLessEqual(len(cleaned), 60)
        self.assertTrue(cleaned.endswith("..."))

    def test_filtering_by_session_and_reason_code(self) -> None:
        self.service.quarantine_fragment(
            session_id="s-a",
            unit_id="G1",
            policy_version=1,
            reason_code=QuarantineReasonCode.TRUNCATED_EOF_FRAME,
            byte_start=100,
            byte_end=120,
            char_start=50,
            snippet="<<adjust {",
            detail="eof",
        )
        self.service.quarantine_fragment(
            session_id="s-b",
            unit_id="G2",
            policy_version=1,
            reason_code=QuarantineReasonCode.INVALID_UTF8_SEQUENCE,
            byte_start=4,
            byte_end=5,
            char_start=2,
            snippet="0x80",
            detail="stray byte",
        )
        sa = self.service.list_entries(session_id="s-a")
        self.assertEqual(len(sa), 1)
        self.assertEqual(sa[0].reason_code, QuarantineReasonCode.TRUNCATED_EOF_FRAME)

        utf8_only = self.service.list_entries(reason_code=QuarantineReasonCode.INVALID_UTF8_SEQUENCE)
        self.assertEqual(len(utf8_only), 1)
        self.assertEqual(utf8_only[0].unit_id, "G2")

    def test_summary_aggregates_reasons_severities_and_sessions(self) -> None:
        self.service.quarantine_fragment(
            session_id="s-1",
            unit_id="G1",
            policy_version=1,
            reason_code=QuarantineReasonCode.STALE_POLICY_VERSION,
            byte_start=0,
            byte_end=20,
            char_start=0,
            snippet="stale frame",
            detail="stale",
        )
        self.service.quarantine_fragment(
            session_id="s-2",
            unit_id="G2",
            policy_version=1,
            reason_code=QuarantineReasonCode.SAFETY_BOUND_VIOLATION,
            byte_start=0,
            byte_end=25,
            char_start=0,
            snippet="temp 790",
            detail="too cold",
        )
        summary = self.service.summarize()
        self.assertEqual(summary.total_count, 2)
        self.assertEqual(summary.sessions_affected, 2)
        self.assertEqual(summary.by_severity.get("critical"), 2)

    def test_unknown_reason_string_coerced_safely(self) -> None:
        entry = self.service.quarantine_fragment(
            session_id="s-coerce",
            unit_id="G1",
            policy_version=1,
            reason_code="UNRECOGNIZED_REASON",
            byte_start=-5,
            byte_end=-1,
            char_start=-3,
            snippet="odd",
            detail="fallback",
        )
        self.assertEqual(entry.reason_code, QuarantineReasonCode.MALFORMED_SYNTAX)
        self.assertEqual(entry.byte_start, 0)
        self.assertEqual(entry.byte_end, 0)

    def test_in_memory_mode_without_sqlite_store(self) -> None:
        mem_svc = RevokedRefQuarantineService(store=None)
        e1 = mem_svc.quarantine_fragment(
            session_id="mem-1",
            unit_id="G1",
            policy_version=1,
            reason_code=QuarantineReasonCode.UNCLOSED_FRAME,
            byte_start=10,
            byte_end=30,
            char_start=5,
            snippet="[[cite:abc",
            detail="unclosed",
        )
        self.assertEqual(e1.record_id, 1)
        self.assertEqual(mem_svc.summarize("mem-1").total_count, 1)
        mem_svc.clear_session_tracking("mem-1")
        self.assertIsNone(mem_svc.get_resync_record("mem-1"))


if __name__ == "__main__":
    unittest.main()
