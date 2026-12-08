from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grate_boiler_cite.boiler_audit_sqlite import (
    AuditStoreError,
    BoilerAuditSqliteStore,
    SopDocumentRecord,
    SopStatus,
    StaleSessionVersionError,
    VersionConflictError,
)


class TestBoilerAuditSqlite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_sqlite_")
        self.store = BoilerAuditSqliteStore(Path(self._tmp.name) / "audit.sqlite3")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_wal_mode_and_initial_seed_snapshot(self) -> None:
        self.assertEqual(self.store.get_journal_mode(), "wal")
        self.assertEqual(self.store.get_current_policy_version(), 1)
        snap = self.store.get_policy_snapshot()
        self.assertIn("SOP-GRATE-01#2026.03", snap.active_keys())
        self.assertIn("SOP-GRATE-01#2024.11", snap.revoked_keys())

    def test_optimistic_lock_version_conflict_and_idempotent_commit_dedup(self) -> None:
        snap_v2 = self.store.revoke_sop(
            expected_version=1,
            doc_id="SOP-GRATE-02",
            revision="2026.02",
            reason="superseded by new flue o2 directive",
        )
        self.assertEqual(snap_v2.policy_version, 2)
        with self.assertRaises(VersionConflictError) as ctx:
            self.store.revoke_sop(
                expected_version=1,
                doc_id="SOP-GRATE-01",
                revision="2026.03",
                reason="stale cas write",
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

        first = self.store.commit_advice_atomic(
            session_id="sess-g1",
            unit_id="G1",
            idempotency_key="idem-001",
            bound_policy_version=2,
            param="primary_air_damper",
            delta_pct=3.5,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=30.0,
            bed_height_mm=500.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertFalse(first.deduplicated)

        retry = self.store.commit_advice_atomic(
            session_id="sess-g1-retry",
            unit_id="G1",
            idempotency_key="idem-001",
            bound_policy_version=2,
            param="primary_air_damper",
            delta_pct=3.5,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=30.0,
            bed_height_mm=500.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertTrue(retry.deduplicated)
        self.assertEqual(retry.advice_id, first.advice_id)
        self.assertEqual(len(self.store.list_committed_advice(unit_id="G1")), 1)

    def test_idempotency_key_payload_mismatch_rejected(self) -> None:
        self.store.commit_advice_atomic(
            session_id="s1",
            unit_id="G1",
            idempotency_key="k-mismatch",
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=2.0,
            furnace_temp_c=910.0,
            target_o2_pct=7.2,
            grate_speed_hz=None,
            bed_height_mm=None,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        with self.assertRaises(AuditStoreError):
            self.store.commit_advice_atomic(
                session_id="s1",
                unit_id="G1",
                idempotency_key="k-mismatch",
                bound_policy_version=1,
                param="primary_air_damper",
                delta_pct=6.0,
                furnace_temp_c=910.0,
                target_o2_pct=7.2,
                grate_speed_hz=None,
                bed_height_mm=None,
                ref_cites=("SOP-GRATE-01#2026.03",),
            )

    def test_stale_session_version_commit_blocked(self) -> None:
        self.store.revoke_sop(
            expected_version=1,
            doc_id="SOP-GRATE-02",
            revision="2026.02",
            reason="emergency revocation",
        )
        with self.assertRaises(StaleSessionVersionError) as ctx:
            self.store.commit_advice_atomic(
                session_id="old-sess",
                unit_id="G2",
                idempotency_key="k-stale",
                bound_policy_version=1,
                param="primary_air_damper",
                delta_pct=1.0,
                furnace_temp_c=905.0,
                target_o2_pct=6.9,
                grate_speed_hz=None,
                bed_height_mm=None,
                ref_cites=("SOP-GRATE-01#2026.03",),
            )
        self.assertEqual(ctx.exception.bound_version, 1)
        self.assertEqual(ctx.exception.active_version, 2)

    def test_policy_rollback_restores_catalog_with_monotonic_version(self) -> None:
        new_doc = SopDocumentRecord(
            doc_id="SOP-GRATE-09",
            revision="2026.04",
            title="新增二次风分级配风规程",
            status=SopStatus.ACTIVE,
            allowed_params=("secondary_air_damper",),
        )
        v2 = self.store.register_or_update_sop(1, new_doc, note="add_sop_09")
        self.assertIn("SOP-GRATE-09#2026.04", v2.active_keys())

        v3 = self.store.rollback_policy(expected_version=2, target_version=1, note="revert_09")
        self.assertEqual(v3.policy_version, 3)
        self.assertNotIn("SOP-GRATE-09#2026.04", v3.active_keys())
        self.assertIn("SOP-GRATE-01#2026.03", v3.active_keys())

    def test_checkpoint_upsert_and_quarantine_aggregation(self) -> None:
        cp = self.store.upsert_checkpoint("sess-cp", "G3", 1, 128, 60, status="open")
        self.assertEqual(cp.bytes_consumed, 128)
        updated = self.store.upsert_checkpoint("sess-cp", "G3", 1, 256, 118, status="finalized")
        loaded = self.store.get_checkpoint("sess-cp")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.bytes_consumed, updated.bytes_consumed)
        self.assertEqual(loaded.status, "finalized")

        self.store.append_quarantine(
            session_id="sess-cp",
            unit_id="G3",
            policy_version=1,
            reason_code="REVOKED_SOP_REFERENCE",
            byte_start=10,
            byte_end=45,
            char_start=5,
            snippet="[[cite:SOP-GRATE-01#2024.11|old]]",
            detail="revoked",
        )
        self.store.append_quarantine(
            session_id="sess-cp",
            unit_id="G3",
            policy_version=1,
            reason_code="REVOKED_SOP_REFERENCE",
            byte_start=50,
            byte_end=90,
            char_start=25,
            snippet="[[cite:SOP-ASH-04#2023.06|old]]",
            detail="revoked",
        )
        counts = self.store.count_quarantine_by_reason("sess-cp")
        self.assertEqual(counts, {"REVOKED_SOP_REFERENCE": 2})


if __name__ == "__main__":
    unittest.main()
