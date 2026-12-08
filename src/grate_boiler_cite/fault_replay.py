"""Deterministic fault replay for stream-cut and policy-cutover traceability.

Each scenario is replayed byte-for-byte under three split strategies (single byte,
random 1..17 byte shards, whole stream) and the persisted quarantine ledger is
asserted to contain the expected reason codes. This proves that unclosed frames are
never silently dropped regardless of where the cut happens.
"""
from __future__ import annotations

import random
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator
from grate_boiler_cite.revoked_ref_quarantine import QuarantineReasonCode


def _split(data: bytes, mode: str, rng: random.Random) -> list[bytes]:
    if mode == "whole":
        return [data]
    if mode == "single_byte":
        return [data[i : i + 1] for i in range(len(data))]
    out: list[bytes] = []
    pos = 0
    while pos < len(data):
        step = rng.randint(1, 17)
        out.append(data[pos : pos + step])
        pos += step
    return out


@dataclass
class ReplayScenario:
    name: str
    stream_factory: Callable[[], bytes]
    # Invoked after the stream has been fed (without finalize); returns the set of
    # quarantine reason codes that must be present in the persisted ledger.
    expected_reasons: frozenset[str]
    cutover: bool = False
    partial_fraction: float = 1.0
    rollback: bool = False


def _scenario_truncated_citation() -> ReplayScenario:
    return ReplayScenario(
        name="truncated_citation_on_stream_cut",
        stream_factory=lambda: (
            "炉膛工况平稳，".encode("utf-8")
            + "[[cite:SOP-GRATE-01#2026.03|4.2.1 稳燃条款，引用未闭合".encode("utf-8")
        ),
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
    )


def _scenario_truncated_adjust() -> ReplayScenario:
    return ReplayScenario(
        name="truncated_adjustment_on_stream_cut",
        stream_factory=lambda: (
            "料层偏厚，".encode("utf-8")
            + '<<adjust {"unit":"G1","param":"grate_speed_hz","delta_pct":2.0,'
              '"furnace_temp_c":920.0,"target_o2_pct":7.1'.encode("utf-8")
        ),
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
    )


def _scenario_partial_then_cut() -> ReplayScenario:
    def factory() -> bytes:
        return (
            "前段正常说明。".encode("utf-8")
            + '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":3.0,'
              '"furnace_temp_c":915.0,"target_o2_pct":7.0,'
              '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"cut-001"}>>'.encode("utf-8")
            + "[[cite:SOP-GRATE-01#2026.03|切版瞬间未闭合引用".encode("utf-8")
        )

    return ReplayScenario(
        name="closed_frame_then_unclosed_on_cut",
        stream_factory=factory,
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
    )


def _scenario_revoke_cutover() -> ReplayScenario:
    def factory() -> bytes:
        return (
            '<<adjust {"unit":"G2","param":"secondary_air_damper","delta_pct":2.0,'
            '"furnace_temp_c":930.0,"target_o2_pct":7.5,'
            '"ref_cites":["SOP-GRATE-02#2026.02"],"idempotency_key":"staged-cut"}>>'.encode("utf-8")
            + "[[cite:SOP-GRATE-02#2026.02|切版时未闭合".encode("utf-8")
        )

    return ReplayScenario(
        name="policy_revoke_cutover_with_open_frame",
        stream_factory=factory,
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.STALE_POLICY_VERSION.value,
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
        cutover=True,
    )


def _scenario_rollback_cutover() -> ReplayScenario:
    def factory() -> bytes:
        return (
            "[[cite:SOP-GRATE-01#2026.03|回滚时未闭合调节".encode("utf-8")
            + '<<adjust {"unit":"G1","param":"bed_height_mm","delta_pct":1.0,'
              '"furnace_temp_c":905.0,"target_o2_pct":6.8'.encode("utf-8")
        )

    return ReplayScenario(
        name="policy_rollback_cutover_with_open_frame",
        stream_factory=factory,
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.UNCLOSED_FRAME.value,
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
        cutover=True,
        rollback=True,
    )


def _scenario_rollback_with_staged() -> ReplayScenario:
    def factory() -> bytes:
        return (
            '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":2.0,'
            '"furnace_temp_c":920.0,"target_o2_pct":7.0,'
            '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"rb-staged"}>>'.encode("utf-8")
            + "[[cite:SOP-GRATE-01#2026.03|回滚未闭合".encode("utf-8")
        )

    return ReplayScenario(
        name="policy_rollback_evicts_staged_adjustment",
        stream_factory=factory,
        expected_reasons=frozenset(
            {
                QuarantineReasonCode.STALE_POLICY_VERSION.value,
                QuarantineReasonCode.TRUNCATED_EOF_FRAME.value,
                QuarantineReasonCode.SESSION_ABANDONED.value,
            }
        ),
        cutover=True,
        rollback=True,
    )


def _replay_once(
    scenario: ReplayScenario,
    mode: str,
    seed: int,
    tmp_root: Path,
) -> dict[str, Any]:
    rng = random.Random(seed)
    data = scenario.stream_factory()
    if scenario.partial_fraction < 1.0:
        data = data[: max(1, int(len(data) * scenario.partial_fraction))]
    chunks = _split(data, mode, rng)

    coord = GrateBoilerCiteCoordinator(tmp_root / f"{scenario.name}-{mode}")
    try:
        unit = "G2" if scenario.cutover and "G2" in data.decode("utf-8", errors="ignore") else "G1"
        sid = coord.open_session(unit, session_id=f"rp-{mode}").session_id
        stage = scenario.cutover
        for chunk in chunks:
            coord.feed_chunk(sid, chunk, finalize=False, stage_adjustments=stage)

        if scenario.cutover:
            current = coord.store.get_current_policy_version()
            if getattr(scenario, "rollback", False):
                # Create a v2 snapshot first, then roll back to v1 -> new v3.
                coord.revoke_sop(
                    expected_version=current,
                    doc_id="SOP-ASH-04",
                    revision="2023.06",
                    reason="replay rollback intermediate",
                )
                coord.rollback_policy(
                    expected_version=current + 1,
                    target_version=1,
                    note="replay rollback",
                )
            else:
                coord.revoke_sop(
                    expected_version=current,
                    doc_id="SOP-GRATE-02",
                    revision="2026.02",
                    reason="replay cutover",
                )
        else:
            coord.abandon_session(sid, reason="replay: stream cut without EOF")

        entries = coord.quarantine.list_entries(session_id=sid, limit=1000)
        reason_codes = frozenset(e.reason_code.value for e in entries)
        committed = len(coord.store.list_committed_advice(unit_id=unit, limit=100))
        checkpoint = coord.store.get_checkpoint(sid)
        return {
            "scenario": scenario.name,
            "mode": mode,
            "reason_codes": sorted(reason_codes),
            "missing_reasons": sorted(scenario.expected_reasons - reason_codes),
            "committed": committed,
            "checkpoint_status": None if checkpoint is None else checkpoint.status,
            "ledger_rows": len(entries),
            "snippets_persisted": all(e.snippet for e in entries),
        }
    finally:
        coord.close()


def run_fault_replay(seed: int = 2026, data_dir: str | Path | None = None) -> dict[str, Any]:
    base = Path(data_dir) if data_dir is not None else Path(tempfile.gettempdir()) / "grate_replay"
    base.mkdir(parents=True, exist_ok=True)
    scenarios = [
        _scenario_truncated_citation(),
        _scenario_truncated_adjust(),
        _scenario_partial_then_cut(),
        _scenario_revoke_cutover(),
        _scenario_rollback_cutover(),
        _scenario_rollback_with_staged(),
    ]
    modes = ("single_byte", "random_chunks", "whole")
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="replay_", dir=str(base)) as tmp:
        tmp_path = Path(tmp)
        for scenario in scenarios:
            for mode_idx, mode in enumerate(modes):
                records.append(
                    _replay_once(scenario, mode, seed + mode_idx, tmp_path)
                )

    failures = [
        rec
        for rec in records
        if rec["missing_reasons"]
        or not rec["snippets_persisted"]
        or rec["checkpoint_status"] not in ("closed", "stale_invalidated")
    ]
    # Cross-mode invariance: every scenario must produce identical reason-code sets
    # across the three split strategies.
    invariant_failures: list[dict[str, Any]] = []
    by_scenario: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_scenario.setdefault(rec["scenario"], []).append(rec)
    for name, recs in by_scenario.items():
        reason_sets = {tuple(r["reason_codes"]) for r in recs}
        if len(reason_sets) != 1:
            invariant_failures.append({"scenario": name, "reason_sets": list(reason_sets)})

    reason_totals: dict[str, int] = {}
    for rec in records:
        for code in rec["reason_codes"]:
            reason_totals[code] = reason_totals.get(code, 0) + 1

    return {
        "ok": not failures and not invariant_failures,
        "seed": seed,
        "scenarios": len(scenarios),
        "modes_per_scenario": len(modes),
        "records": records,
        "failures": failures,
        "split_invariant_failures": invariant_failures,
        "reason_code_totals": reason_totals,
    }
