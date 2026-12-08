from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Iterable

from grate_boiler_cite.advice_commit_arbiter.contracts import (
    ArbiterActionKind,
    ArbitratedDecision,
    SessionArbiterSummary,
)
from grate_boiler_cite.boiler_audit_sqlite.contracts import (
    AuditStoreError,
    StaleSessionVersionError,
)
from grate_boiler_cite.boiler_audit_sqlite.service import BoilerAuditSqliteStore
from grate_boiler_cite.citation_answer_fsm.contracts import (
    AdjustmentFrame,
    CitationFrame,
    NarrativeDelta,
    ParseFaultEvent,
    ParsedEvent,
)
from grate_boiler_cite.revoked_ref_quarantine.contracts import QuarantineReasonCode
from grate_boiler_cite.revoked_ref_quarantine.service import RevokedRefQuarantineService
from grate_boiler_cite.sop_revocation_guard.service import SopRevocationGuard


@dataclass
class _SessionLedger:
    session_id: str
    unit_id: str
    bound_policy_version: int
    lock: threading.RLock
    early_emitted_chars: int = 0
    staged_adjustments: list[AdjustmentFrame] = field(default_factory=list)
    committed_count: int = 0
    deduplicated_count: int = 0
    quarantined_count: int = 0
    stale_blocked: bool = False


class AdviceCommitArbiter:
    """Arbitrates incremental early-emit narrative vs buffered & version-checked advice commits."""

    def __init__(
        self,
        store: BoilerAuditSqliteStore,
        guard: SopRevocationGuard,
        quarantine: RevokedRefQuarantineService,
    ) -> None:
        self._store = store
        self._guard = guard
        self._quarantine = quarantine
        # Registry lock only guards the ledger map. Per-session serialization uses
        # each ledger's own lock so independent boiler units never convoy.
        self._registry_lock = threading.RLock()
        self._sessions: dict[str, _SessionLedger] = {}

    def register_session(
        self,
        session_id: str,
        unit_id: str,
        bound_policy_version: int,
    ) -> SessionArbiterSummary:
        with self._registry_lock:
            ledger = self._ensure_ledger(session_id, unit_id, bound_policy_version)
        with ledger.lock:
            return self._summarize(ledger)

    def arbitrate_events(
        self,
        *,
        session_id: str,
        unit_id: str,
        bound_policy_version: int,
        events: Iterable[ParsedEvent],
        stage_adjustments: bool = False,
    ) -> list[ArbitratedDecision]:
        decisions: list[ArbitratedDecision] = []
        with self._registry_lock:
            ledger = self._ensure_ledger(session_id, unit_id, bound_policy_version)
        with ledger.lock:
            for event in events:
                if isinstance(event, NarrativeDelta):
                    decisions.append(self._handle_narrative(ledger, event))
                elif isinstance(event, CitationFrame):
                    decisions.append(self._handle_citation(ledger, event))
                elif isinstance(event, AdjustmentFrame):
                    if stage_adjustments:
                        ledger.staged_adjustments.append(event)
                        decisions.append(
                            ArbitratedDecision(
                                action=ArbiterActionKind.STAGE_ADJUSTMENT,
                                session_id=ledger.session_id,
                                unit_id=ledger.unit_id,
                                policy_version=ledger.bound_policy_version,
                                detail=f"buffered adjustment '{event.idempotency_key}' pending commit",
                            )
                        )
                    else:
                        decisions.append(self._validate_and_commit_adjustment(ledger, event))
                elif isinstance(event, ParseFaultEvent):
                    decisions.append(self._handle_parse_fault(ledger, event))
        return decisions

    def commit_staged(self, session_id: str) -> list[ArbitratedDecision]:
        decisions: list[ArbitratedDecision] = []
        with self._registry_lock:
            ledger = self._sessions.get(session_id)
        if ledger is None:
            return decisions
        with ledger.lock:
            if not ledger.staged_adjustments:
                return decisions
            pending = list(ledger.staged_adjustments)
            ledger.staged_adjustments.clear()
            for frame in pending:
                decisions.append(self._validate_and_commit_adjustment(ledger, frame))
        return decisions

    def invalidate_stale_session(
        self,
        session_id: str,
        live_policy_version: int,
    ) -> list[ArbitratedDecision]:
        decisions: list[ArbitratedDecision] = []
        with self._registry_lock:
            ledger = self._sessions.get(session_id)
        if ledger is None:
            return decisions
        with ledger.lock:
            if ledger.bound_policy_version == live_policy_version:
                return decisions
            ledger.stale_blocked = True
            pending = list(ledger.staged_adjustments)
            ledger.staged_adjustments.clear()
            for frame in pending:
                entry = self._quarantine.quarantine_fragment(
                    session_id=ledger.session_id,
                    unit_id=ledger.unit_id,
                    policy_version=ledger.bound_policy_version,
                    reason_code=QuarantineReasonCode.STALE_POLICY_VERSION,
                    byte_start=frame.byte_start,
                    byte_end=frame.byte_end,
                    char_start=frame.char_start,
                    snippet=frame.raw_snippet,
                    detail=(
                        f"uncommitted adjustment evicted: session bound v{ledger.bound_policy_version}, "
                        f"active policy v{live_policy_version}"
                    ),
                )
                ledger.quarantined_count += 1
                decisions.append(
                    ArbitratedDecision(
                        action=ArbiterActionKind.QUARANTINE_REJECTED,
                        session_id=ledger.session_id,
                        unit_id=ledger.unit_id,
                        policy_version=ledger.bound_policy_version,
                        quarantine=entry,
                        detail=entry.detail,
                    )
                )
        return decisions

    def get_session_summary(self, session_id: str) -> SessionArbiterSummary | None:
        with self._registry_lock:
            ledger = self._sessions.get(session_id)
        if ledger is None:
            return None
        with ledger.lock:
            return self._summarize(ledger)

    def _handle_narrative(
        self,
        ledger: _SessionLedger,
        event: NarrativeDelta,
    ) -> ArbitratedDecision:
        ledger.early_emitted_chars += len(event.text)
        return ArbitratedDecision(
            action=ArbiterActionKind.EARLY_EMIT_NARRATIVE,
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            policy_version=ledger.bound_policy_version,
            narrative_text=event.text,
            detail="read-only narrative early-emitted incrementally",
        )

    def _handle_citation(
        self,
        ledger: _SessionLedger,
        event: CitationFrame,
    ) -> ArbitratedDecision:
        outcome = self._guard.verify_citation(
            event.doc_id,
            event.revision,
            policy_version=ledger.bound_policy_version,
        )
        if outcome.is_revoked:
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=QuarantineReasonCode.REVOKED_SOP_REFERENCE,
                byte_start=event.byte_start,
                byte_end=event.byte_end,
                char_start=event.char_start,
                snippet=f"[[cite:{event.citation_key()}|{event.clause_ref}]]",
                detail=f"inline citation targets revoked SOP {event.citation_key()}: {outcome.reason}",
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                citation_key=event.citation_key(),
                citation_active=False,
                quarantine=entry,
                detail=entry.detail,
            )
        if not outcome.is_active:
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=QuarantineReasonCode.UNKNOWN_SOP_REFERENCE,
                byte_start=event.byte_start,
                byte_end=event.byte_end,
                char_start=event.char_start,
                snippet=f"[[cite:{event.citation_key()}|{event.clause_ref}]]",
                detail=outcome.reason,
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                citation_key=event.citation_key(),
                citation_active=False,
                quarantine=entry,
                detail=entry.detail,
            )
        return ArbitratedDecision(
            action=ArbiterActionKind.RECORD_CITATION,
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            policy_version=ledger.bound_policy_version,
            citation_key=event.citation_key(),
            citation_active=True,
            detail=f"verified active SOP {event.citation_key()}",
        )

    def _validate_and_commit_adjustment(
        self,
        ledger: _SessionLedger,
        frame: AdjustmentFrame,
    ) -> ArbitratedDecision:
        if frame.unit != ledger.unit_id:
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=QuarantineReasonCode.MALFORMED_SYNTAX,
                byte_start=frame.byte_start,
                byte_end=frame.byte_end,
                char_start=frame.char_start,
                snippet=frame.raw_snippet,
                detail=(
                    f"unit isolation violation: session owns unit '{ledger.unit_id}', "
                    f"frame targeted unit '{frame.unit}'"
                ),
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                quarantine=entry,
                detail=entry.detail,
            )

        report = self._guard.verify_adjustment(
            bound_policy_version=ledger.bound_policy_version,
            param=frame.param,
            delta_pct=frame.delta_pct,
            furnace_temp_c=frame.furnace_temp_c,
            target_o2_pct=frame.target_o2_pct,
            grate_speed_hz=frame.grate_speed_hz,
            bed_height_mm=frame.bed_height_mm,
            ref_cites=frame.ref_cites,
            check_live_version=True,
        )
        if not report.allowed:
            if report.reason_code == "STALE_POLICY_VERSION":
                ledger.stale_blocked = True
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=report.reason_code,
                byte_start=frame.byte_start,
                byte_end=frame.byte_end,
                char_start=frame.char_start,
                snippet=frame.raw_snippet,
                detail=report.detail,
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                quarantine=entry,
                detail=report.detail,
            )

        try:
            record = self._store.commit_advice_atomic(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                idempotency_key=frame.idempotency_key,
                bound_policy_version=ledger.bound_policy_version,
                param=frame.param,
                delta_pct=frame.delta_pct,
                furnace_temp_c=frame.furnace_temp_c,
                target_o2_pct=frame.target_o2_pct,
                grate_speed_hz=frame.grate_speed_hz,
                bed_height_mm=frame.bed_height_mm,
                ref_cites=report.active_cites,
            )
        except StaleSessionVersionError as exc:
            ledger.stale_blocked = True
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=QuarantineReasonCode.STALE_POLICY_VERSION,
                byte_start=frame.byte_start,
                byte_end=frame.byte_end,
                char_start=frame.char_start,
                snippet=frame.raw_snippet,
                detail=str(exc),
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                quarantine=entry,
                detail=str(exc),
            )
        except AuditStoreError as exc:
            entry = self._quarantine.quarantine_fragment(
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                reason_code=QuarantineReasonCode.MALFORMED_SYNTAX,
                byte_start=frame.byte_start,
                byte_end=frame.byte_end,
                char_start=frame.char_start,
                snippet=frame.raw_snippet,
                detail=str(exc),
            )
            ledger.quarantined_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.QUARANTINE_REJECTED,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=ledger.bound_policy_version,
                quarantine=entry,
                detail=str(exc),
            )

        if record.deduplicated:
            ledger.deduplicated_count += 1
            return ArbitratedDecision(
                action=ArbiterActionKind.DEDUPLICATED_ADVICE,
                session_id=ledger.session_id,
                unit_id=ledger.unit_id,
                policy_version=record.policy_version,
                advice=record,
                detail=f"idempotency key '{record.idempotency_key}' returned existing advice #{record.advice_id}",
            )

        ledger.committed_count += 1
        return ArbitratedDecision(
            action=ArbiterActionKind.COMMIT_ADVICE,
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            policy_version=record.policy_version,
            advice=record,
            detail=f"committed executable advice #{record.advice_id} for {record.unit_id}.{record.param}",
        )

    def _handle_parse_fault(
        self,
        ledger: _SessionLedger,
        event: ParseFaultEvent,
    ) -> ArbitratedDecision:
        entry = self._quarantine.quarantine_fragment(
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            policy_version=ledger.bound_policy_version,
            reason_code=event.reason_code,
            byte_start=event.byte_start,
            byte_end=event.byte_end,
            char_start=event.char_start,
            snippet=event.snippet,
            detail=event.detail,
        )
        ledger.quarantined_count += 1
        return ArbitratedDecision(
            action=ArbiterActionKind.QUARANTINE_REJECTED,
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            policy_version=ledger.bound_policy_version,
            quarantine=entry,
            detail=event.detail,
        )

    def _ensure_ledger(
        self,
        session_id: str,
        unit_id: str,
        bound_policy_version: int,
    ) -> _SessionLedger:
        ledger = self._sessions.get(session_id)
        if ledger is None:
            ledger = _SessionLedger(
                session_id=session_id,
                unit_id=unit_id,
                bound_policy_version=bound_policy_version,
                lock=threading.RLock(),
            )
            self._sessions[session_id] = ledger
        return ledger

    @staticmethod
    def _summarize(ledger: _SessionLedger) -> SessionArbiterSummary:
        return SessionArbiterSummary(
            session_id=ledger.session_id,
            unit_id=ledger.unit_id,
            bound_policy_version=ledger.bound_policy_version,
            early_emitted_chars=ledger.early_emitted_chars,
            staged_adjustments=len(ledger.staged_adjustments),
            committed_count=ledger.committed_count,
            deduplicated_count=ledger.deduplicated_count,
            quarantined_count=ledger.quarantined_count,
            stale_blocked=ledger.stale_blocked,
        )
