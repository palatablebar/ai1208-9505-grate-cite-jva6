from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator
from grate_boiler_cite.furnace_stream_hub import SessionLifecycleState
from grate_boiler_cite.revoked_ref_quarantine import QuarantineReasonCode


class TestUnclosedFrameTraceability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_trace_")
        self.coord = GrateBoilerCiteCoordinator(Path(self._tmp.name) / "trace")

    def tearDown(self) -> None:
        self.coord.close()
        self._tmp.cleanup()

    def _reasons(self, sid: str) -> set[str]:
        return {e.reason_code.value for e in self.coord.quarantine.list_entries(session_id=sid, limit=1000)}

    def test_stream_cut_persists_truncated_citation(self) -> None:
        sid = self.coord.open_session("G1", session_id="cut-cite").session_id
        stream = (
            "工况平稳。".encode("utf-8")
            + "[[cite:SOP-GRATE-01#2026.03|未闭合引用".encode("utf-8")
        )
        for i in range(0, len(stream), 16):
            self.coord.feed_chunk(sid, stream[i : i + 16])
        result = self.coord.abandon_session(sid, reason="unit test cut")
        reasons = self._reasons(sid)
        self.assertIn(QuarantineReasonCode.TRUNCATED_EOF_FRAME.value, reasons)
        self.assertIn(QuarantineReasonCode.SESSION_ABANDONED.value, reasons)
        # Ledger rows survive in SQLite and carry snippets for audit.
        entries = self.coord.quarantine.list_entries(session_id=sid, limit=1000)
        self.assertTrue(all(e.snippet for e in entries))
        self.assertEqual(
            self.coord.hub.get_session(sid).state, SessionLifecycleState.CLOSED
        )
        self.assertTrue(any(q["reason_code"] == "SESSION_ABANDONED" for q in result["quarantined"]))

    def test_stream_cut_persists_truncated_adjustment(self) -> None:
        sid = self.coord.open_session("G1", session_id="cut-adj").session_id
        stream = (
            '<<adjust {"unit":"G1","param":"grate_speed_hz","delta_pct":2.0,'
            '"furnace_temp_c":920.0,"target_o2_pct":7.1'.encode("utf-8")
        )
        self.coord.feed_chunk(sid, stream)
        self.coord.abandon_session(sid)
        reasons = self._reasons(sid)
        self.assertIn(QuarantineReasonCode.TRUNCATED_EOF_FRAME.value, reasons)
        self.assertIn(QuarantineReasonCode.SESSION_ABANDONED.value, reasons)

    def test_closed_frame_committed_before_cut_remains_available(self) -> None:
        sid = self.coord.open_session("G1", session_id="cut-mixed").session_id
        good = (
            '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":3.0,'
            '"furnace_temp_c":915.0,"target_o2_pct":7.0,'
            '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"good-1"}>>'
        ).encode("utf-8")
        tail = "[[cite:SOP-GRATE-01#2026.03|尾部未闭合".encode("utf-8")
        self.coord.feed_chunk(sid, good + tail)
        self.coord.abandon_session(sid)
        self.assertEqual(
            len(self.coord.store.list_committed_advice(unit_id="G1")), 1
        )
        reasons = self._reasons(sid)
        self.assertIn(QuarantineReasonCode.TRUNCATED_EOF_FRAME.value, reasons)

    def test_revoke_cutover_evicts_staged_and_quarantines_open_frame(self) -> None:
        sid = self.coord.open_session("G2", session_id="cut-revoke").session_id
        staged = (
            '<<adjust {"unit":"G2","param":"secondary_air_damper","delta_pct":2.0,'
            '"furnace_temp_c":930.0,"target_o2_pct":7.5,'
            '"ref_cites":["SOP-GRATE-02#2026.02"],"idempotency_key":"staged-1"}>>'
        ).encode("utf-8")
        open_tail = "[[cite:SOP-GRATE-02#2026.02|未闭合".encode("utf-8")
        self.coord.feed_chunk(sid, staged + open_tail, stage_adjustments=True)
        ver = self.coord.store.get_current_policy_version()
        out = self.coord.revoke_sop(
            expected_version=ver,
            doc_id="SOP-GRATE-02",
            revision="2026.02",
            reason="cutover test",
        )
        self.assertIn(sid, out["invalidated_sessions"])
        reasons = self._reasons(sid)
        self.assertIn(QuarantineReasonCode.STALE_POLICY_VERSION.value, reasons)
        self.assertIn(QuarantineReasonCode.TRUNCATED_EOF_FRAME.value, reasons)
        self.assertIn(QuarantineReasonCode.SESSION_ABANDONED.value, reasons)
        # Nothing from the stale session was committed.
        self.assertEqual(
            len(self.coord.store.list_committed_advice(unit_id="G2")), 0
        )
        self.assertEqual(
            self.coord.hub.get_session(sid).state, SessionLifecycleState.CLOSED
        )

    def test_rollback_cutover_quarantines_unclosed_frame(self) -> None:
        sid = self.coord.open_session("G1", session_id="cut-rollback").session_id
        self.coord.feed_chunk(
            sid, "[[cite:SOP-GRATE-01#2026.03|回滚未闭合".encode("utf-8")
        )
        ver = self.coord.store.get_current_policy_version()
        self.coord.revoke_sop(
            expected_version=ver,
            doc_id="SOP-ASH-04",
            revision="2023.06",
            reason="intermediate",
        )
        self.coord.rollback_policy(expected_version=ver + 1, target_version=1)
        reasons = self._reasons(sid)
        self.assertIn(QuarantineReasonCode.SESSION_ABANDONED.value, reasons)
        self.assertTrue(
            reasons
            & {
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.UNCLOSED_FRAME.value,
            }
        )

    def test_abandon_is_idempotent_and_does_not_reopen(self) -> None:
        sid = self.coord.open_session("G1", session_id="cut-idem").session_id
        self.coord.feed_chunk(sid, "正常文本".encode("utf-8"))
        first = self.coord.abandon_session(sid)
        second = self.coord.abandon_session(sid)
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        # A clean stream with no unclosed frame only gets the abandonment marker
        # when residual bytes existed; repeated abandon adds nothing.
        entries = self.coord.quarantine.list_entries(session_id=sid, limit=1000)
        self.assertEqual(
            [e.reason_code.value for e in entries].count(
                QuarantineReasonCode.SESSION_ABANDONED.value
            ),
            1,
        )

    def test_feeds_after_abandon_are_rejected(self) -> None:
        from grate_boiler_cite.furnace_stream_hub import SessionClosedError

        sid = self.coord.open_session("G1", session_id="cut-closed").session_id
        self.coord.feed_chunk(sid, b"abc")
        self.coord.abandon_session(sid)
        with self.assertRaises(SessionClosedError):
            self.coord.feed_chunk(sid, b"more")


class TestMultiUnitConcurrencyIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_conc_")
        self.coord = GrateBoilerCiteCoordinator(Path(self._tmp.name) / "conc")

    def tearDown(self) -> None:
        self.coord.close()
        self._tmp.cleanup()

    def _frame(self, unit: str, idx: int) -> bytes:
        return (
            f"机组{unit}第{idx}段说明。"
            f"[[cite:SOP-GRATE-01#2026.03|4.2.{idx % 9 + 1}]]"
            f'<<adjust {{"unit":"{unit}","param":"primary_air_damper","delta_pct":1.0,'
            f'"furnace_temp_c":910.0,"target_o2_pct":7.0,'
            f'"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"{unit}-{idx}"}}>>'
        ).encode("utf-8")

    def test_concurrent_units_commit_all_frames_without_cross_talk(self) -> None:
        units = ["G1", "G2", "G3", "G4"]
        frames = 60
        sessions = {u: self.coord.open_session(u, session_id=f"c-{u}").session_id for u in units}
        errors: list[BaseException] = []

        def worker(unit: str) -> None:
            try:
                stream = b"".join(self._frame(unit, i) for i in range(frames))
                shards = [stream[i : i + 16] for i in range(0, len(stream), 16)]
                for idx, shard in enumerate(shards):
                    self.coord.feed_chunk(
                        sessions[unit], shard, finalize=(idx == len(shards) - 1)
                    )
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(u,)) for u in units]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for unit in units:
            rows = self.coord.store.list_committed_advice(unit_id=unit, limit=frames + 10)
            self.assertEqual(len(rows), frames)
            self.assertTrue(all(r.unit_id == unit for r in rows))
        # Per-session buffered peak stays at the shard size regardless of unit count.
        for unit in units:
            desc = self.coord.hub.get_session(sessions[unit])
            self.assertLessEqual(desc.peak_buffered_bytes, 16)

    def test_concurrent_mixed_split_strategies_remain_isolated(self) -> None:
        # Each unit uses a different shard size concurrently; cross-session state
        # leaks would corrupt canonical offsets or commit the wrong unit's frames.
        units = ["G1", "G2", "G3", "G4"]
        shard_sizes = {"G1": 1, "G2": 16, "G3": 7, "G4": 0}
        frames = 40
        sessions = {u: self.coord.open_session(u, session_id=f"mix-{u}").session_id for u in units}
        errors: list[BaseException] = []

        def worker(unit: str) -> None:
            try:
                stream = b"".join(self._frame(unit, i) for i in range(frames))
                size = shard_sizes[unit]
                shards = [stream] if size == 0 else [
                    stream[i : i + size] for i in range(0, len(stream), size)
                ]
                for idx, shard in enumerate(shards):
                    self.coord.feed_chunk(
                        sessions[unit], shard, finalize=(idx == len(shards) - 1)
                    )
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(u,)) for u in units]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for unit in units:
            rows = self.coord.store.list_committed_advice(unit_id=unit, limit=frames + 10)
            self.assertEqual(len(rows), frames)
            self.assertTrue(all(r.unit_id == unit for r in rows))
            # Idempotency keys stay unique and well-scoped despite interleaved feeds.
            self.assertEqual(len({r.idempotency_key for r in rows}), frames)
            self.assertTrue(all(k.startswith(f"{unit}-") for k in {r.idempotency_key for r in rows}))

    def test_concurrent_cutover_quarantines_each_stale_session(self) -> None:
        units = ["G1", "G2"]
        sessions = {u: self.coord.open_session(u, session_id=f"stale-{u}").session_id for u in units}
        barrier = threading.Barrier(2)

        def worker(unit: str) -> None:
            self.coord.feed_chunk(
                sessions[unit],
                (
                    f'<<adjust {{"unit":"{unit}","param":"primary_air_damper","delta_pct":1.0,'
                    f'"furnace_temp_c":910.0,"target_o2_pct":7.0,'
                    f'"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"k-{unit}"}}>>'
                    f"[[cite:SOP-GRATE-01#2026.03|未闭合{unit}"
                ).encode("utf-8"),
                stage_adjustments=True,
            )
            barrier.wait()

        threads = [threading.Thread(target=worker, args=(u,)) for u in units]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ver = self.coord.store.get_current_policy_version()
        out = self.coord.revoke_sop(
            expected_version=ver,
            doc_id="SOP-GRATE-01",
            revision="2026.03",
            reason="global cutover",
        )
        self.assertEqual(set(out["invalidated_sessions"]), set(sessions.values()))
        for unit in units:
            reasons = {
                e.reason_code.value
                for e in self.coord.quarantine.list_entries(
                    session_id=sessions[unit], limit=1000
                )
            }
            self.assertIn(QuarantineReasonCode.STALE_POLICY_VERSION.value, reasons)
            self.assertIn(QuarantineReasonCode.SESSION_ABANDONED.value, reasons)


if __name__ == "__main__":
    unittest.main()
