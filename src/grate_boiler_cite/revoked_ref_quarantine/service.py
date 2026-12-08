from __future__ import annotations

import threading
from datetime import datetime, timezone

from grate_boiler_cite.boiler_audit_sqlite.contracts import QuarantineLedgerRow
from grate_boiler_cite.boiler_audit_sqlite.service import BoilerAuditSqliteStore
from grate_boiler_cite.revoked_ref_quarantine.contracts import (
    QuarantineEntry,
    QuarantineReasonCode,
    QuarantineSeverity,
    QuarantineSummary,
    ResyncRecord,
)

_SEVERITY_BY_REASON: dict[QuarantineReasonCode, QuarantineSeverity] = {
    QuarantineReasonCode.INVALID_UTF8_SEQUENCE: QuarantineSeverity.WARN,
    QuarantineReasonCode.EXCESSIVE_NESTING: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.UNCLOSED_FRAME: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.TRUNCATED_EOF_FRAME: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.MALFORMED_SYNTAX: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.BUFFER_QUOTA_EXCEEDED: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.UNKNOWN_SOP_REFERENCE: QuarantineSeverity.BLOCK,
    QuarantineReasonCode.REVOKED_SOP_REFERENCE: QuarantineSeverity.CRITICAL,
    QuarantineReasonCode.SAFETY_BOUND_VIOLATION: QuarantineSeverity.CRITICAL,
    QuarantineReasonCode.STALE_POLICY_VERSION: QuarantineSeverity.CRITICAL,
    QuarantineReasonCode.SESSION_ABANDONED: QuarantineSeverity.CRITICAL,
}


def sanitize_snippet(raw: str, max_len: int = 200) -> str:
    """Strip unsafe control bytes and clip snippet cleanly for audit logs."""
    cleaned = "".join(
        ch if (ch >= " " or ch in ("\t", "\n")) else f"\\x{ord(ch):02x}"
        for ch in raw
    )
    cleaned = cleaned.replace("\n", "\\n")
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3] + "..."


def _coerce_reason(reason: QuarantineReasonCode | str) -> QuarantineReasonCode:
    if isinstance(reason, QuarantineReasonCode):
        return reason
    try:
        return QuarantineReasonCode(str(reason))
    except ValueError:
        return QuarantineReasonCode.MALFORMED_SYNTAX


class RevokedRefQuarantineService:
    """Isolates revoked citations, malformed/truncated fragments, and stale frames without halting streams."""

    def __init__(self, store: BoilerAuditSqliteStore | None = None) -> None:
        self._store = store
        # Only guards the in-memory fallback list and resync counters. The SQLite
        # ledger serializes itself, so hot-path quarantines from different units do
        # not convoy behind a service-wide Python lock around disk I/O.
        self._lock = threading.RLock()
        self._memory_entries: list[QuarantineEntry] = []
        self._resync_state: dict[str, ResyncRecord] = {}
        self._next_local_id = 1

    def severity_for(self, reason: QuarantineReasonCode | str) -> QuarantineSeverity:
        code = _coerce_reason(reason)
        return _SEVERITY_BY_REASON.get(code, QuarantineSeverity.BLOCK)

    def quarantine_fragment(
        self,
        *,
        session_id: str,
        unit_id: str,
        policy_version: int,
        reason_code: QuarantineReasonCode | str,
        byte_start: int,
        byte_end: int,
        char_start: int,
        snippet: str,
        detail: str,
    ) -> QuarantineEntry:
        code = _coerce_reason(reason_code)
        severity = self.severity_for(code)
        safe_snippet = sanitize_snippet(snippet)
        safe_start = max(0, int(byte_start))
        safe_end = max(safe_start, int(byte_end))
        safe_char = max(0, int(char_start))

        if self._store is not None:
            # Disk write runs without the in-memory lock; SQLite serializes itself.
            row: QuarantineLedgerRow = self._store.append_quarantine(
                session_id=session_id,
                unit_id=unit_id,
                policy_version=policy_version,
                reason_code=code.value,
                byte_start=safe_start,
                byte_end=safe_end,
                char_start=safe_char,
                snippet=safe_snippet,
                detail=detail,
            )
            entry = QuarantineEntry(
                record_id=row.record_id,
                session_id=row.session_id,
                unit_id=row.unit_id,
                policy_version=row.policy_version,
                reason_code=code,
                severity=severity,
                byte_start=row.byte_start,
                byte_end=row.byte_end,
                char_start=row.char_start,
                snippet=row.snippet,
                detail=row.detail,
                recorded_at=row.recorded_at,
            )
        else:
            with self._lock:
                record_id = self._next_local_id
                self._next_local_id += 1
                entry = QuarantineEntry(
                    record_id=record_id,
                    session_id=session_id,
                    unit_id=unit_id,
                    policy_version=policy_version,
                    reason_code=code,
                    severity=severity,
                    byte_start=safe_start,
                    byte_end=safe_end,
                    char_start=safe_char,
                    snippet=safe_snippet,
                    detail=detail,
                    recorded_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                )
                self._memory_entries.append(entry)

        with self._lock:
            prev = self._resync_state.get(session_id)
            next_count = 1 if prev is None else prev.resync_count + 1
            self._resync_state[session_id] = ResyncRecord(
                session_id=session_id,
                resync_count=next_count,
                last_recovered_byte_offset=safe_end,
                last_reason_code=code.value,
            )
        return entry

    def get_resync_record(self, session_id: str) -> ResyncRecord | None:
        with self._lock:
            return self._resync_state.get(session_id)

    def list_entries(
        self,
        *,
        session_id: str | None = None,
        reason_code: QuarantineReasonCode | str | None = None,
        limit: int = 200,
    ) -> list[QuarantineEntry]:
        target_reason = _coerce_reason(reason_code) if reason_code is not None else None
        if self._store is not None:
            rows = self._store.list_quarantine(session_id=session_id, limit=limit)
            entries = [
                QuarantineEntry(
                    record_id=row.record_id,
                    session_id=row.session_id,
                    unit_id=row.unit_id,
                    policy_version=row.policy_version,
                    reason_code=_coerce_reason(row.reason_code),
                    severity=self.severity_for(row.reason_code),
                    byte_start=row.byte_start,
                    byte_end=row.byte_end,
                    char_start=row.char_start,
                    snippet=row.snippet,
                    detail=row.detail,
                    recorded_at=row.recorded_at,
                )
                for row in rows
            ]
        else:
            with self._lock:
                entries = [
                    item
                    for item in self._memory_entries
                    if session_id is None or item.session_id == session_id
                ][:limit]
        if target_reason is not None:
            entries = [item for item in entries if item.reason_code is target_reason]
        return entries

    def summarize(self, session_id: str | None = None) -> QuarantineSummary:
        entries = self.list_entries(session_id=session_id, limit=10000)
        by_reason: dict[str, int] = {}
        by_severity: dict[str, int] = {}
        sessions: set[str] = set()
        for item in entries:
            by_reason[item.reason_code.value] = by_reason.get(item.reason_code.value, 0) + 1
            by_severity[item.severity.value] = by_severity.get(item.severity.value, 0) + 1
            sessions.add(item.session_id)
        return QuarantineSummary(
            total_count=len(entries),
            by_reason=by_reason,
            by_severity=by_severity,
            sessions_affected=len(sessions),
        )

    def clear_session_tracking(self, session_id: str) -> None:
        with self._lock:
            self._resync_state.pop(session_id, None)
