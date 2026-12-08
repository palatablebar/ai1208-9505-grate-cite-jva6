from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grate_boiler_cite.boiler_audit_sqlite import BoilerAuditSqliteStore
from grate_boiler_cite.sop_revocation_guard import (
    GuardDecision,
    SafetyBoundsConfig,
    SopRevocationGuard,
)


class TestSopRevocationGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_guard_")
        self.store = BoilerAuditSqliteStore(Path(self._tmp.name) / "guard.sqlite3")
        self.guard = SopRevocationGuard(self.store, SafetyBoundsConfig())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_active_sop_and_safe_combustion_parameters_allowed(self) -> None:
        cite = self.guard.verify_citation("SOP-GRATE-01", "2026.03", policy_version=1)
        self.assertTrue(cite.is_active)
        self.assertFalse(cite.is_revoked)

        report = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=4.5,
            furnace_temp_c=915.0,
            target_o2_pct=7.2,
            grate_speed_hz=32.0,
            bed_height_mm=540.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertTrue(report.allowed)
        self.assertEqual(report.decision, GuardDecision.ALLOW)

    def test_revoked_clause_overrides_active_citation_and_temp_redline(self) -> None:
        report = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=2.0,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=30.0,
            bed_height_mm=500.0,
            ref_cites=("SOP-GRATE-01#2026.03", "SOP-GRATE-01#2024.11"),
        )
        self.assertFalse(report.allowed)
        self.assertEqual(report.decision, GuardDecision.BLOCK_REVOKED_SOP)
        self.assertEqual(report.reason_code, "REVOKED_SOP_REFERENCE")
        self.assertEqual(report.revoked_cites, ("SOP-GRATE-01#2024.11",))
        self.assertEqual(report.active_cites, ("SOP-GRATE-01#2026.03",))

        low_temp = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=2.0,
            furnace_temp_c=842.0,
            target_o2_pct=7.0,
            grate_speed_hz=30.0,
            bed_height_mm=500.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertFalse(low_temp.allowed)
        self.assertEqual(low_temp.decision, GuardDecision.BLOCK_SAFETY_BOUND)
        self.assertEqual(low_temp.reason_code, "SAFETY_BOUND_VIOLATION")

    def test_flue_oxygen_damper_delta_and_grate_speed_violations(self) -> None:
        report = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="grate_speed_hz",
            delta_pct=22.0,
            furnace_temp_c=1180.0,
            target_o2_pct=3.1,
            grate_speed_hz=68.0,
            bed_height_mm=1020.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertFalse(report.allowed)
        self.assertEqual(report.decision, GuardDecision.BLOCK_SAFETY_BOUND)
        self.assertEqual(len(report.bound_violations), 5)

    def test_low_temp_aggressive_primary_air_cut_blocked(self) -> None:
        report = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=-10.5,
            furnace_temp_c=865.0,
            target_o2_pct=6.5,
            grate_speed_hz=28.0,
            bed_height_mm=480.0,
            ref_cites=("SOP-GRATE-01#2026.03",),
        )
        self.assertFalse(report.allowed)
        self.assertEqual(report.decision, GuardDecision.BLOCK_SAFETY_BOUND)
        self.assertTrue(any("primary air reduction" in v for v in report.bound_violations))

    def test_unknown_sop_and_unauthorized_parameter_blocked(self) -> None:
        unknown = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=2.0,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=None,
            bed_height_mm=None,
            ref_cites=("SOP-UNKNOWN#9999.01",),
        )
        self.assertEqual(unknown.decision, GuardDecision.BLOCK_UNKNOWN_SOP)

        unauth_param = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="grate_speed_hz",
            delta_pct=2.0,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=30.0,
            bed_height_mm=None,
            ref_cites=("SOP-GRATE-02#2026.02",),
        )
        self.assertEqual(unauth_param.decision, GuardDecision.BLOCK_UNKNOWN_SOP)
        self.assertIn("not authorized", unauth_param.detail)

    def test_stale_bound_version_blocked_after_policy_revocation(self) -> None:
        self.store.revoke_sop(
            expected_version=1,
            doc_id="SOP-GRATE-02",
            revision="2026.02",
            reason="retired in v2",
        )
        report = self.guard.verify_adjustment(
            bound_policy_version=1,
            param="primary_air_damper",
            delta_pct=2.0,
            furnace_temp_c=920.0,
            target_o2_pct=7.0,
            grate_speed_hz=None,
            bed_height_mm=None,
            ref_cites=("SOP-GRATE-01#2026.03",),
            check_live_version=True,
        )
        self.assertEqual(report.decision, GuardDecision.BLOCK_STALE_VERSION)
        self.assertEqual(report.reason_code, "STALE_POLICY_VERSION")


if __name__ == "__main__":
    unittest.main()
