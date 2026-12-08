from __future__ import annotations

from grate_boiler_cite.boiler_audit_sqlite.contracts import PolicySnapshot, SopStatus
from grate_boiler_cite.boiler_audit_sqlite.service import BoilerAuditSqliteStore
from grate_boiler_cite.sop_revocation_guard.contracts import (
    AdjustmentGuardReport,
    CitationCheckOutcome,
    GuardDecision,
    SafetyBoundsConfig,
)


class SopRevocationGuard:
    """Validates SOP revision validity, deny-wins revocation lists, and combustion safety bounds."""

    def __init__(
        self,
        store: BoilerAuditSqliteStore,
        bounds: SafetyBoundsConfig | None = None,
    ) -> None:
        self._store = store
        self._bounds = bounds or SafetyBoundsConfig()
        self._bounds.validate()

    @property
    def bounds(self) -> SafetyBoundsConfig:
        return self._bounds

    def verify_citation(
        self,
        doc_id: str,
        revision: str,
        policy_version: int | None = None,
    ) -> CitationCheckOutcome:
        snapshot = self._store.get_policy_snapshot(policy_version)
        return self._check_citation_in_snapshot(doc_id, revision, snapshot)

    def verify_citation_key(
        self,
        citation_key: str,
        policy_version: int | None = None,
    ) -> CitationCheckOutcome:
        if "#" not in citation_key:
            ver = policy_version if policy_version is not None else self._store.get_current_policy_version()
            return CitationCheckOutcome(
                citation_key=citation_key,
                is_active=False,
                is_revoked=False,
                title="",
                reason="citation key missing '#' revision separator",
                policy_version=ver,
                allowed_params=(),
            )
        doc_id, revision = citation_key.split("#", 1)
        return self.verify_citation(doc_id.strip(), revision.strip(), policy_version=policy_version)

    def verify_adjustment(
        self,
        *,
        bound_policy_version: int,
        param: str,
        delta_pct: float,
        furnace_temp_c: float,
        target_o2_pct: float,
        grate_speed_hz: float | None,
        bed_height_mm: float | None,
        ref_cites: tuple[str, ...],
        check_live_version: bool = True,
    ) -> AdjustmentGuardReport:
        if check_live_version:
            live_version = self._store.get_current_policy_version()
            if live_version != bound_policy_version:
                return AdjustmentGuardReport(
                    allowed=False,
                    decision=GuardDecision.BLOCK_STALE_VERSION,
                    reason_code="STALE_POLICY_VERSION",
                    policy_version=bound_policy_version,
                    active_cites=(),
                    revoked_cites=(),
                    unknown_cites=(),
                    bound_violations=(),
                    detail=(
                        f"session policy v{bound_policy_version} is stale; "
                        f"current active policy is v{live_version}"
                    ),
                )

        snapshot = self._store.get_policy_snapshot(bound_policy_version)
        dedup_cites = tuple(dict.fromkeys(ref_cites))
        active_cites: list[str] = []
        revoked_cites: list[str] = []
        unknown_cites: list[str] = []
        revoked_reasons: list[str] = []
        permitted_params: set[str] = set()

        for cite_key in dedup_cites:
            if "#" not in cite_key:
                unknown_cites.append(cite_key)
                continue
            doc_id, revision = cite_key.split("#", 1)
            outcome = self._check_citation_in_snapshot(doc_id.strip(), revision.strip(), snapshot)
            if outcome.is_revoked:
                revoked_cites.append(outcome.citation_key)
                revoked_reasons.append(f"{outcome.citation_key}: {outcome.reason}")
            elif outcome.is_active:
                active_cites.append(outcome.citation_key)
                permitted_params.update(outcome.allowed_params)
            else:
                unknown_cites.append(outcome.citation_key)

        if revoked_cites:
            return AdjustmentGuardReport(
                allowed=False,
                decision=GuardDecision.BLOCK_REVOKED_SOP,
                reason_code="REVOKED_SOP_REFERENCE",
                policy_version=snapshot.policy_version,
                active_cites=tuple(active_cites),
                revoked_cites=tuple(revoked_cites),
                unknown_cites=tuple(unknown_cites),
                bound_violations=(),
                detail="revoked SOP blocks adjustment (deny-wins): " + "; ".join(revoked_reasons),
            )

        if unknown_cites or not active_cites:
            return AdjustmentGuardReport(
                allowed=False,
                decision=GuardDecision.BLOCK_UNKNOWN_SOP,
                reason_code="UNKNOWN_SOP_REFERENCE",
                policy_version=snapshot.policy_version,
                active_cites=tuple(active_cites),
                revoked_cites=(),
                unknown_cites=tuple(unknown_cites),
                bound_violations=(),
                detail=(
                    "adjustment cites unregistered SOPs: " + ", ".join(unknown_cites)
                    if unknown_cites
                    else "adjustment must reference at least one active SOP"
                ),
            )

        if param not in permitted_params:
            return AdjustmentGuardReport(
                allowed=False,
                decision=GuardDecision.BLOCK_UNKNOWN_SOP,
                reason_code="UNKNOWN_SOP_REFERENCE",
                policy_version=snapshot.policy_version,
                active_cites=tuple(active_cites),
                revoked_cites=(),
                unknown_cites=(),
                bound_violations=(),
                detail=f"parameter '{param}' is not authorized by cited SOPs {active_cites}",
            )

        violations = self._evaluate_safety_bounds(
            param=param,
            delta_pct=delta_pct,
            furnace_temp_c=furnace_temp_c,
            target_o2_pct=target_o2_pct,
            grate_speed_hz=grate_speed_hz,
            bed_height_mm=bed_height_mm,
        )
        if violations:
            return AdjustmentGuardReport(
                allowed=False,
                decision=GuardDecision.BLOCK_SAFETY_BOUND,
                reason_code="SAFETY_BOUND_VIOLATION",
                policy_version=snapshot.policy_version,
                active_cites=tuple(active_cites),
                revoked_cites=(),
                unknown_cites=(),
                bound_violations=tuple(violations),
                detail="combustion safety bound violation: " + "; ".join(violations),
            )

        return AdjustmentGuardReport(
            allowed=True,
            decision=GuardDecision.ALLOW,
            reason_code="OK",
            policy_version=snapshot.policy_version,
            active_cites=tuple(active_cites),
            revoked_cites=(),
            unknown_cites=(),
            bound_violations=(),
            detail="all cited SOPs active and combustion bounds satisfied",
        )

    def _check_citation_in_snapshot(
        self,
        doc_id: str,
        revision: str,
        snapshot: PolicySnapshot,
    ) -> CitationCheckOutcome:
        key = f"{doc_id}#{revision}"
        record = snapshot.lookup(doc_id, revision)
        if record is None:
            return CitationCheckOutcome(
                citation_key=key,
                is_active=False,
                is_revoked=False,
                title="",
                reason=f"SOP {key} not found in policy v{snapshot.policy_version}",
                policy_version=snapshot.policy_version,
                allowed_params=(),
            )
        if record.status is SopStatus.REVOKED:
            return CitationCheckOutcome(
                citation_key=key,
                is_active=False,
                is_revoked=True,
                title=record.title,
                reason=record.revocation_reason or f"SOP {key} is revoked",
                policy_version=snapshot.policy_version,
                allowed_params=(),
            )
        return CitationCheckOutcome(
            citation_key=key,
            is_active=True,
            is_revoked=False,
            title=record.title,
            reason="active",
            policy_version=snapshot.policy_version,
            allowed_params=record.allowed_params,
        )

    def _evaluate_safety_bounds(
        self,
        *,
        param: str,
        delta_pct: float,
        furnace_temp_c: float,
        target_o2_pct: float,
        grate_speed_hz: float | None,
        bed_height_mm: float | None,
    ) -> list[str]:
        b = self._bounds
        violations: list[str] = []
        if furnace_temp_c < b.min_furnace_temp_c or furnace_temp_c > b.max_furnace_temp_c:
            violations.append(
                f"furnace_temp_c={furnace_temp_c:.1f} outside [{b.min_furnace_temp_c:.1f}, {b.max_furnace_temp_c:.1f}]"
            )
        if target_o2_pct < b.min_flue_o2_pct or target_o2_pct > b.max_flue_o2_pct:
            violations.append(
                f"target_o2_pct={target_o2_pct:.2f} outside [{b.min_flue_o2_pct:.2f}, {b.max_flue_o2_pct:.2f}]"
            )
        if abs(delta_pct) > b.max_damper_delta_pct:
            violations.append(
                f"|delta_pct|={abs(delta_pct):.2f} exceeds max {b.max_damper_delta_pct:.2f}"
            )
        if grate_speed_hz is not None and (
            grate_speed_hz < b.min_grate_speed_hz or grate_speed_hz > b.max_grate_speed_hz
        ):
            violations.append(
                f"grate_speed_hz={grate_speed_hz:.2f} outside [{b.min_grate_speed_hz:.2f}, {b.max_grate_speed_hz:.2f}]"
            )
        if bed_height_mm is not None and (
            bed_height_mm < b.min_bed_height_mm or bed_height_mm > b.max_bed_height_mm
        ):
            violations.append(
                f"bed_height_mm={bed_height_mm:.1f} outside [{b.min_bed_height_mm:.1f}, {b.max_bed_height_mm:.1f}]"
            )
        if (
            param == "primary_air_damper"
            and furnace_temp_c < b.low_temp_throttle_guard_c
            and delta_pct < b.low_temp_max_air_cut_pct
        ):
            violations.append(
                f"aggressive primary air reduction ({delta_pct:.1f}%) prohibited below {b.low_temp_throttle_guard_c:.1f}C"
            )
        return violations
