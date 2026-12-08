from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SopStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


class AuditStoreError(RuntimeError):
    """Base error raised by the SQLite boiler audit store."""


class VersionConflictError(AuditStoreError):
    """Raised when an optimistic-lock policy update fails CAS verification."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"policy version conflict: expected={expected_version}, actual={actual_version}"
        )


class StaleSessionVersionError(AuditStoreError):
    """Raised when a session bound to an outdated policy attempts a state commit."""

    def __init__(self, session_id: str, bound_version: int, active_version: int) -> None:
        self.session_id = session_id
        self.bound_version = bound_version
        self.active_version = active_version
        super().__init__(
            f"stale session {session_id}: bound={bound_version}, active={active_version}"
        )


@dataclass(frozen=True)
class SopDocumentRecord:
    doc_id: str
    revision: str
    title: str
    status: SopStatus
    allowed_params: tuple[str, ...] = field(default_factory=tuple)
    revocation_reason: str = ""
    updated_version: int = 1

    def citation_key(self) -> str:
        return f"{self.doc_id}#{self.revision}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "revision": self.revision,
            "citation_key": self.citation_key(),
            "title": self.title,
            "status": self.status.value,
            "allowed_params": list(self.allowed_params),
            "revocation_reason": self.revocation_reason,
            "updated_version": self.updated_version,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SopDocumentRecord":
        return cls(
            doc_id=str(raw["doc_id"]).strip(),
            revision=str(raw["revision"]).strip(),
            title=str(raw.get("title", "")).strip(),
            status=SopStatus(str(raw.get("status", "active")).lower()),
            allowed_params=tuple(str(p) for p in raw.get("allowed_params", ())),
            revocation_reason=str(raw.get("revocation_reason", "")),
            updated_version=int(raw.get("updated_version", 1)),
        )


@dataclass(frozen=True)
class PolicySnapshot:
    policy_version: int
    created_at: str
    note: str
    documents: tuple[SopDocumentRecord, ...]

    def lookup(self, doc_id: str, revision: str) -> SopDocumentRecord | None:
        for item in self.documents:
            if item.doc_id == doc_id and item.revision == revision:
                return item
        return None

    def revoked_keys(self) -> frozenset[str]:
        return frozenset(
            item.citation_key()
            for item in self.documents
            if item.status is SopStatus.REVOKED
        )

    def active_keys(self) -> frozenset[str]:
        return frozenset(
            item.citation_key()
            for item in self.documents
            if item.status is SopStatus.ACTIVE
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "created_at": self.created_at,
            "note": self.note,
            "active_count": len(self.active_keys()),
            "revoked_count": len(self.revoked_keys()),
            "documents": [doc.to_dict() for doc in self.documents],
        }


@dataclass(frozen=True)
class SessionCheckpoint:
    session_id: str
    unit_id: str
    bound_policy_version: int
    bytes_consumed: int
    chars_consumed: int
    status: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "bound_policy_version": self.bound_policy_version,
            "bytes_consumed": self.bytes_consumed,
            "chars_consumed": self.chars_consumed,
            "status": self.status,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommittedAdviceRecord:
    advice_id: int
    session_id: str
    unit_id: str
    idempotency_key: str
    policy_version: int
    param: str
    delta_pct: float
    furnace_temp_c: float
    target_o2_pct: float
    grate_speed_hz: float | None
    bed_height_mm: float | None
    ref_cites: tuple[str, ...]
    payload_hash: str
    committed_at: str
    deduplicated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "advice_id": self.advice_id,
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "idempotency_key": self.idempotency_key,
            "policy_version": self.policy_version,
            "param": self.param,
            "delta_pct": self.delta_pct,
            "furnace_temp_c": self.furnace_temp_c,
            "target_o2_pct": self.target_o2_pct,
            "grate_speed_hz": self.grate_speed_hz,
            "bed_height_mm": self.bed_height_mm,
            "ref_cites": list(self.ref_cites),
            "payload_hash": self.payload_hash,
            "committed_at": self.committed_at,
            "deduplicated": self.deduplicated,
        }


@dataclass(frozen=True)
class QuarantineLedgerRow:
    record_id: int
    session_id: str
    unit_id: str
    policy_version: int
    reason_code: str
    byte_start: int
    byte_end: int
    char_start: int
    snippet: str
    detail: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "policy_version": self.policy_version,
            "reason_code": self.reason_code,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "snippet": self.snippet,
            "detail": self.detail,
            "recorded_at": self.recorded_at,
        }
