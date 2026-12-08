from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class QuarantineSeverity(str, Enum):
    WARN = "warn"
    BLOCK = "block"
    CRITICAL = "critical"


class QuarantineReasonCode(str, Enum):
    INVALID_UTF8_SEQUENCE = "INVALID_UTF8_SEQUENCE"
    EXCESSIVE_NESTING = "EXCESSIVE_NESTING"
    UNCLOSED_FRAME = "UNCLOSED_FRAME"
    TRUNCATED_EOF_FRAME = "TRUNCATED_EOF_FRAME"
    MALFORMED_SYNTAX = "MALFORMED_SYNTAX"
    REVOKED_SOP_REFERENCE = "REVOKED_SOP_REFERENCE"
    UNKNOWN_SOP_REFERENCE = "UNKNOWN_SOP_REFERENCE"
    SAFETY_BOUND_VIOLATION = "SAFETY_BOUND_VIOLATION"
    STALE_POLICY_VERSION = "STALE_POLICY_VERSION"
    BUFFER_QUOTA_EXCEEDED = "BUFFER_QUOTA_EXCEEDED"
    SESSION_ABANDONED = "SESSION_ABANDONED"


@dataclass(frozen=True)
class QuarantineEntry:
    record_id: int
    session_id: str
    unit_id: str
    policy_version: int
    reason_code: QuarantineReasonCode
    severity: QuarantineSeverity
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
            "reason_code": self.reason_code.value,
            "severity": self.severity.value,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "snippet": self.snippet,
            "detail": self.detail,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class ResyncRecord:
    session_id: str
    resync_count: int
    last_recovered_byte_offset: int
    last_reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "resync_count": self.resync_count,
            "last_recovered_byte_offset": self.last_recovered_byte_offset,
            "last_reason_code": self.last_reason_code,
        }


@dataclass(frozen=True)
class QuarantineSummary:
    total_count: int
    by_reason: dict[str, int]
    by_severity: dict[str, int]
    sessions_affected: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_count": self.total_count,
            "by_reason": dict(self.by_reason),
            "by_severity": dict(self.by_severity),
            "sessions_affected": self.sessions_affected,
        }
