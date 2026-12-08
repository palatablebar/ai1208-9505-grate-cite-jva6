from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from grate_boiler_cite.cjk_utf8_assembler.contracts import AssemblerBatch


class SessionLifecycleState(str, Enum):
    OPEN = "open"
    FINALIZED = "finalized"
    INVALIDATED = "invalidated"
    CLOSED = "closed"


class StreamHubError(RuntimeError):
    """Base error for furnace stream hub operations."""


class BackpressureQuotaError(StreamHubError):
    """Raised when per-session or global stream buffer quota would be exceeded."""

    def __init__(self, scope: str, current_bytes: int, incoming_bytes: int, limit_bytes: int) -> None:
        self.scope = scope
        self.current_bytes = current_bytes
        self.incoming_bytes = incoming_bytes
        self.limit_bytes = limit_bytes
        super().__init__(
            f"{scope} buffer quota exceeded: current={current_bytes} + incoming={incoming_bytes} > limit={limit_bytes}"
        )


class SessionNotFoundError(StreamHubError):
    """Raised when an operation references an unknown session_id."""


class SessionClosedError(StreamHubError):
    """Raised when bytes are pushed to a finalized, invalidated, or closed session."""


@dataclass(frozen=True)
class StreamHubConfig:
    max_session_buffer_bytes: int = 65536
    global_buffer_quota_bytes: int = 1048576
    compact_threshold_bytes: int = 8192
    max_active_sessions: int = 64
    strip_leading_bom: bool = True
    checkpoint_min_interval_bytes: int = 4096

    def validate(self) -> None:
        if self.max_session_buffer_bytes < 64:
            raise ValueError("max_session_buffer_bytes must be >= 64")
        if self.global_buffer_quota_bytes < self.max_session_buffer_bytes:
            raise ValueError("global_buffer_quota_bytes must be >= max_session_buffer_bytes")
        if self.compact_threshold_bytes < 32:
            raise ValueError("compact_threshold_bytes must be >= 32")
        if self.max_active_sessions < 1:
            raise ValueError("max_active_sessions must be >= 1")
        if self.checkpoint_min_interval_bytes < 0:
            raise ValueError("checkpoint_min_interval_bytes must be >= 0")


@dataclass(frozen=True)
class StreamSessionDescriptor:
    session_id: str
    unit_id: str
    bound_policy_version: int
    state: SessionLifecycleState
    buffered_bytes: int
    total_bytes_ingested: int
    total_chars_assembled: int
    peak_buffered_bytes: int
    compaction_count: int
    bom_stripped: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "bound_policy_version": self.bound_policy_version,
            "state": self.state.value,
            "buffered_bytes": self.buffered_bytes,
            "total_bytes_ingested": self.total_bytes_ingested,
            "total_chars_assembled": self.total_chars_assembled,
            "peak_buffered_bytes": self.peak_buffered_bytes,
            "compaction_count": self.compaction_count,
            "bom_stripped": self.bom_stripped,
        }


@dataclass(frozen=True)
class IntakeChunkResult:
    session_id: str
    unit_id: str
    bound_policy_version: int
    batch: AssemblerBatch
    buffered_bytes_after: int
    total_bytes_ingested: int
    compacted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "bound_policy_version": self.bound_policy_version,
            "batch": self.batch.to_dict(),
            "buffered_bytes_after": self.buffered_bytes_after,
            "total_bytes_ingested": self.total_bytes_ingested,
            "compacted": self.compacted,
        }
