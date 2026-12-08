from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grate_boiler_cite.boiler_audit_sqlite import BoilerAuditSqliteStore
from grate_boiler_cite.furnace_stream_hub import (
    BackpressureQuotaError,
    BoundedByteRing,
    FurnaceStreamHub,
    SessionClosedError,
    SessionLifecycleState,
    SessionNotFoundError,
    StreamHubConfig,
)


class TestFurnaceStreamHub(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_hub_")
        self.store = BoilerAuditSqliteStore(Path(self._tmp.name) / "hub.sqlite3")
        self.hub = FurnaceStreamHub(
            self.store,
            StreamHubConfig(
                max_session_buffer_bytes=128,
                global_buffer_quota_bytes=200,
                compact_threshold_bytes=48,
                max_active_sessions=4,
            ),
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_bounded_buffer_backpressure_and_multi_unit_isolation(self) -> None:
        s1 = self.hub.open_session("G1", session_id="hub-g1")
        s2 = self.hub.open_session("G2", session_id="hub-g2")
        self.assertEqual(s1.bound_policy_version, 1)
        self.assertEqual(s2.bound_policy_version, 1)

        self.hub.push_raw("hub-g1", b"A" * 100)
        with self.assertRaises(BackpressureQuotaError) as ctx_sess:
            self.hub.push_raw("hub-g1", b"B" * 40)
        self.assertEqual(ctx_sess.exception.scope, "session")

        self.hub.push_raw("hub-g2", b"C" * 90)
        with self.assertRaises(BackpressureQuotaError) as ctx_global:
            self.hub.push_raw("hub-g2", b"D" * 20)
        self.assertEqual(ctx_global.exception.scope, "global")

        r1 = self.hub.drain_session("hub-g1")
        r2 = self.hub.drain_session("hub-g2")
        self.assertEqual(r1.batch.text, "A" * 100)
        self.assertEqual(r2.batch.text, "C" * 90)
        self.assertEqual(self.hub.memory_stats()["global_buffered_bytes"], 0)

    def test_ring_compaction_reclaims_consumed_prefix_linearly(self) -> None:
        ring = BoundedByteRing(max_bytes=256, compact_threshold=40)
        ring.push(b"0123456789" * 6)
        part1, comp1 = ring.drain(max_bytes=20)
        self.assertEqual(len(part1), 20)
        self.assertFalse(comp1)
        part2, comp2 = ring.drain(max_bytes=25)
        self.assertEqual(len(part2), 25)
        self.assertTrue(comp2)
        self.assertEqual(ring.unread_bytes, 15)
        self.assertGreaterEqual(ring.compaction_count, 1)

    def test_cross_chunk_cjk_isolated_between_concurrent_sessions(self) -> None:
        self.hub.open_session("G1", session_id="iso-1")
        self.hub.open_session("G2", session_id="iso-2")
        b_g1 = "一号炉排温度".encode("utf-8")
        b_g2 = "二号炉排氧量".encode("utf-8")

        out1 = self.hub.ingest_chunk("iso-1", b_g1[:4]).batch.text
        out2 = self.hub.ingest_chunk("iso-2", b_g2[:5]).batch.text
        out1 += self.hub.ingest_chunk("iso-1", b_g1[4:]).batch.text
        out2 += self.hub.ingest_chunk("iso-2", b_g2[5:]).batch.text

        self.assertEqual(out1, "一号炉排温度")
        self.assertEqual(out2, "二号炉排氧量")

    def test_invalidate_stale_sessions_preserves_residual_and_blocks_new_writes(self) -> None:
        self.hub.open_session("G1", session_id="stale-1")
        self.hub.push_raw("stale-1", b"pending bytes")
        self.store.revoke_sop(1, "SOP-GRATE-02", "2026.02", "policy upgrade")
        invalidated = self.hub.invalidate_stale_sessions(live_policy_version=2)
        self.assertEqual(invalidated, ["stale-1"])
        desc = self.hub.get_session("stale-1")
        self.assertEqual(desc.state, SessionLifecycleState.INVALIDATED)
        # Residual bytes are retained (not silently dropped) so the coordinator can
        # drain them through the pipeline and quarantine unclosed frames.
        self.assertEqual(desc.buffered_bytes, len(b"pending bytes"))
        self.assertEqual(self.hub.memory_stats()["global_buffered_bytes"], len(b"pending bytes"))
        with self.assertRaises(SessionClosedError):
            self.hub.push_raw("stale-1", b"more")

        residual = self.hub.drain_residual("stale-1")
        self.assertEqual(residual.batch.text, "pending bytes")
        self.assertEqual(self.hub.memory_stats()["global_buffered_bytes"], 0)
        self.hub.close_session("stale-1")
        self.assertEqual(self.hub.get_session("stale-1").state, SessionLifecycleState.CLOSED)

    def test_max_active_sessions_enforced_and_released_on_close(self) -> None:
        for idx in range(4):
            self.hub.open_session(f"G{idx}", session_id=f"cap-{idx}")
        with self.assertRaises(BackpressureQuotaError):
            self.hub.open_session("G9", session_id="cap-overflow")
        self.hub.close_session("cap-0")
        reopened = self.hub.open_session("G9", session_id="cap-new")
        self.assertEqual(reopened.unit_id, "G9")

    def test_checkpoint_writes_are_throttled_but_final_state_is_flushed(self) -> None:
        store = BoilerAuditSqliteStore(Path(self._tmp.name) / "throttle.sqlite3")
        self.addCleanup(store.close)
        hub = FurnaceStreamHub(
            store,
            StreamHubConfig(
                max_session_buffer_bytes=4096,
                global_buffer_quota_bytes=8192,
                compact_threshold_bytes=4096,
                max_active_sessions=4,
                checkpoint_min_interval_bytes=256,
            ),
        )
        hub.open_session("G1", session_id="throttle-1")
        write_counter = {"n": 0}
        original = store.upsert_checkpoint

        def counting_upsert(*args, **kwargs):  # type: ignore[no-untyped-def]
            write_counter["n"] += 1
            return original(*args, **kwargs)

        store.upsert_checkpoint = counting_upsert  # type: ignore[method-assign]
        # 30 shards of 32 bytes = 960 bytes; without throttling this would be 30+
        # checkpoint writes, with a 256-byte interval it must be far fewer.
        for idx in range(30):
            hub.ingest_chunk("throttle-1", bytes([65 + (idx % 26)]) * 32)
        intermediate_writes = write_counter["n"]
        self.assertLess(intermediate_writes, 30)
        # Finalize forces a flush so the durable checkpoint reflects the true offset.
        hub.finalize_session("throttle-1")
        checkpoint = store.get_checkpoint("throttle-1")
        self.assertEqual(checkpoint.bytes_consumed, 960)
        self.assertEqual(checkpoint.status, "finalized")

    def test_zero_interval_disables_throttling(self) -> None:
        store = BoilerAuditSqliteStore(Path(self._tmp.name) / "nothrottle.sqlite3")
        self.addCleanup(store.close)
        hub = FurnaceStreamHub(
            store,
            StreamHubConfig(
                max_session_buffer_bytes=4096,
                global_buffer_quota_bytes=8192,
                compact_threshold_bytes=4096,
                max_active_sessions=4,
                checkpoint_min_interval_bytes=0,
            ),
        )
        hub.open_session("G1", session_id="nothrottle-1")
        write_counter = {"n": 0}
        original = store.upsert_checkpoint

        def counting_upsert(*args, **kwargs):  # type: ignore[no-untyped-def]
            write_counter["n"] += 1
            return original(*args, **kwargs)

        store.upsert_checkpoint = counting_upsert  # type: ignore[method-assign]
        for _ in range(5):
            hub.ingest_chunk("nothrottle-1", b"abcdefgh")
        # With a zero interval every ingest advances the durable checkpoint.
        self.assertGreaterEqual(write_counter["n"], 5)

    def test_finalize_and_unknown_session_error_handling(self) -> None:
        self.hub.open_session("G1", session_id="fin-1")
        self.hub.ingest_chunk("fin-1", b"\xef\xbb\xbf" + "正常结束".encode("utf-8"))
        fin = self.hub.finalize_session("fin-1")
        self.assertEqual(fin.buffered_bytes_after, 0)
        desc = self.hub.get_session("fin-1")
        self.assertTrue(desc.bom_stripped)
        self.assertEqual(desc.state, SessionLifecycleState.FINALIZED)
        with self.assertRaises(SessionNotFoundError):
            self.hub.get_session("does-not-exist")


if __name__ == "__main__":
    unittest.main()
