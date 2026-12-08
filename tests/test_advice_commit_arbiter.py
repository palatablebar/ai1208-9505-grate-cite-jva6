from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grate_boiler_cite.advice_commit_arbiter import (
    AdviceCommitArbiter,
    ArbiterActionKind,
)
from grate_boiler_cite.boiler_audit_sqlite import BoilerAuditSqliteStore
from grate_boiler_cite.citation_answer_fsm import (
    AdjustmentFrame,
    CitationFrame,
    NarrativeDelta,
    ParseFaultEvent,
)
from grate_boiler_cite.revoked_ref_quarantine import (
    QuarantineReasonCode,
    RevokedRefQuarantineService,
)
from grate_boiler_cite.sop_revocation_guard import SopRevocationGuard


def _make_adjustment(
    *,
    unit: str = "G1",
    param: str = "primary_air_damper",
    delta_pct: float = 4.0,
    furnace_temp_c: float = 920.0,
    target_o2_pct: float = 7.0,
    ref_cites: tuple[str, ...] = ("SOP-GRATE-01#2026.03",),
    idempotency_key: str = "k-1",
) -> AdjustmentFrame:
    return AdjustmentFrame(
        unit=unit,
        param=param,
        delta_pct=delta_pct,
        furnace_temp_c=furnace_temp_c,
        target_o2_pct=target_o2_pct,
        grate_speed_hz=32.0,
        bed_height_mm=520.0,
        ref_cites=ref_cites,
        idempotency_key=idempotency_key,
        remark="steady burn",
        byte_start=40,
        byte_end=160,
        char_start=20,
        char_end=100,
        raw_snippet=f'{{"unit":"{unit}","param":"{param}"}}',
    )


class TestAdviceCommitArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_arbiter_")
        self.store = BoilerAuditSqliteStore(Path(self._tmp.name) / "arbiter.sqlite3")
        self.guard = SopRevocationGuard(self.store)
        self.quarantine = RevokedRefQuarantineService(self.store)
        self.arbiter = AdviceCommitArbiter(self.store, self.guard, self.quarantine)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_narrative_early_emitted_while_adjustment_buffered_and_committed(self) -> None:
        events = [
            NarrativeDelta("当前炉膛稳燃。", 0, 21, 0, 7),
            CitationFrame("SOP-GRATE-01", "2026.03", "4.2 一次风", 21, 60, 7, 35),
            _make_adjustment(idempotency_key="arb-stage-1"),
        ]
        decisions = self.arbiter.arbitrate_events(
            session_id="s-early",
            unit_id="G1",
            bound_policy_version=1,
            events=events,
            stage_adjustments=True,
        )
        self.assertEqual(decisions[0].action, ArbiterActionKind.EARLY_EMIT_NARRATIVE)
        self.assertEqual(decisions[0].narrative_text, "当前炉膛稳燃。")
        self.assertEqual(decisions[1].action, ArbiterActionKind.RECORD_CITATION)
        self.assertEqual(decisions[2].action, ArbiterActionKind.STAGE_ADJUSTMENT)
        self.assertEqual(len(self.store.list_committed_advice(unit_id="G1")), 0)

        committed = self.arbiter.commit_staged("s-early")
        self.assertEqual(len(committed), 1)
        self.assertEqual(committed[0].action, ArbiterActionKind.COMMIT_ADVICE)
        self.assertEqual(len(self.store.list_committed_advice(unit_id="G1")), 1)

    def test_policy_upgrade_blocks_stale_session_dirty_commit(self) -> None:
        self.arbiter.arbitrate_events(
            session_id="s-stale",
            unit_id="G1",
            bound_policy_version=1,
            events=[_make_adjustment(idempotency_key="stale-dirty-1")],
            stage_adjustments=True,
        )
        self.store.revoke_sop(1, "SOP-GRATE-01", "2026.03", "superseded by emergency order")

        decisions = self.arbiter.commit_staged("s-stale")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].action, ArbiterActionKind.QUARANTINE_REJECTED)
        self.assertIsNotNone(decisions[0].quarantine)
        self.assertEqual(
            decisions[0].quarantine.reason_code,
            QuarantineReasonCode.STALE_POLICY_VERSION,
        )
        self.assertEqual(len(self.store.list_committed_advice(unit_id="G1")), 0)
        summary = self.arbiter.get_session_summary("s-stale")
        self.assertIsNotNone(summary)
        self.assertTrue(summary.stale_blocked)

    def test_invalidate_stale_session_evicts_all_staged_frames(self) -> None:
        self.arbiter.arbitrate_events(
            session_id="s-evict",
            unit_id="G2",
            bound_policy_version=1,
            events=[
                _make_adjustment(unit="G2", idempotency_key="ev-1"),
                _make_adjustment(unit="G2", idempotency_key="ev-2"),
            ],
            stage_adjustments=True,
        )
        evicted = self.arbiter.invalidate_stale_session("s-evict", live_policy_version=2)
        self.assertEqual(len(evicted), 2)
        self.assertTrue(
            all(
                d.quarantine is not None
                and d.quarantine.reason_code is QuarantineReasonCode.STALE_POLICY_VERSION
                for d in evicted
            )
        )
        self.assertEqual(self.arbiter.get_session_summary("s-evict").staged_adjustments, 0)

    def test_revoked_inline_citation_and_revoked_adjustment_quarantined(self) -> None:
        decisions = self.arbiter.arbitrate_events(
            session_id="s-rev",
            unit_id="G1",
            bound_policy_version=1,
            events=[
                CitationFrame("SOP-GRATE-01", "2024.11", "旧版压风", 0, 30, 0, 18),
                _make_adjustment(
                    ref_cites=("SOP-GRATE-01#2026.03", "SOP-GRATE-01#2024.11"),
                    idempotency_key="rev-adj",
                ),
            ],
        )
        self.assertEqual(len(decisions), 2)
        self.assertTrue(all(d.action is ArbiterActionKind.QUARANTINE_REJECTED for d in decisions))
        self.assertTrue(
            all(
                d.quarantine.reason_code is QuarantineReasonCode.REVOKED_SOP_REFERENCE
                for d in decisions
                if d.quarantine is not None
            )
        )

    def test_cross_unit_adjustment_blocked_by_session_isolation(self) -> None:
        decisions = self.arbiter.arbitrate_events(
            session_id="s-unit-g1",
            unit_id="G1",
            bound_policy_version=1,
            events=[_make_adjustment(unit="G3", idempotency_key="wrong-unit")],
        )
        self.assertEqual(decisions[0].action, ArbiterActionKind.QUARANTINE_REJECTED)
        self.assertIn("unit isolation violation", decisions[0].detail)
        self.assertEqual(len(self.store.list_committed_advice()), 0)

    def test_duplicate_idempotency_key_and_parse_fault_handling(self) -> None:
        adj = _make_adjustment(idempotency_key="idem-repeat")
        fault = ParseFaultEvent(
            reason_code="TRUNCATED_EOF_FRAME",
            byte_start=200,
            byte_end=220,
            char_start=120,
            char_end=140,
            snippet="<<adjust {",
            detail="truncated at eof",
        )
        decisions = self.arbiter.arbitrate_events(
            session_id="s-dup",
            unit_id="G1",
            bound_policy_version=1,
            events=[adj, adj, fault],
        )
        self.assertEqual(decisions[0].action, ArbiterActionKind.COMMIT_ADVICE)
        self.assertEqual(decisions[1].action, ArbiterActionKind.DEDUPLICATED_ADVICE)
        self.assertEqual(decisions[2].action, ArbiterActionKind.QUARANTINE_REJECTED)
        summary = self.arbiter.get_session_summary("s-dup")
        self.assertEqual(summary.committed_count, 1)
        self.assertEqual(summary.deduplicated_count, 1)
        self.assertEqual(summary.quarantined_count, 1)


if __name__ == "__main__":
    unittest.main()
