from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass

from grate_boiler_cite.boiler_audit_sqlite.service import BoilerAuditSqliteStore
from grate_boiler_cite.cjk_utf8_assembler.contracts import AssemblerBatch, Utf8AssemblerConfig
from grate_boiler_cite.cjk_utf8_assembler.service import IncrementalUtf8Assembler
from grate_boiler_cite.furnace_stream_hub.contracts import (
    BackpressureQuotaError,
    IntakeChunkResult,
    SessionClosedError,
    SessionLifecycleState,
    SessionNotFoundError,
    StreamHubConfig,
    StreamHubError,
    StreamSessionDescriptor,
)


class BoundedByteRing:
    """Amortized O(1) bounded bytearray stream buffer with cursor offset compaction."""

    def __init__(self, max_bytes: int, compact_threshold: int = 8192) -> None:
        self._buf = bytearray()
        self._read_pos = 0
        self._max_bytes = max_bytes
        self._compact_threshold = compact_threshold
        self._peak_unread = 0
        self._compactions = 0

    @property
    def unread_bytes(self) -> int:
        return len(self._buf) - self._read_pos

    @property
    def peak_unread_bytes(self) -> int:
        return self._peak_unread

    @property
    def compaction_count(self) -> int:
        return self._compactions

    def push(self, chunk: bytes | bytearray | memoryview) -> int:
        size = len(chunk)
        if size == 0:
            return 0
        if self.unread_bytes + size > self._max_bytes:
            raise BackpressureQuotaError("session", self.unread_bytes, size, self._max_bytes)
        self._buf.extend(chunk)
        unread = self.unread_bytes
        if unread > self._peak_unread:
            self._peak_unread = unread
        return size

    def drain(self, max_bytes: int | None = None) -> tuple[bytes, bool]:
        available = self.unread_bytes
        if available == 0:
            return b"", False
        take = available if max_bytes is None else min(available, max(0, max_bytes))
        end = self._read_pos + take
        data = bytes(self._buf[self._read_pos : end])
        self._read_pos = end
        compacted = self._maybe_compact()
        return data, compacted

    def clear(self) -> int:
        dropped = self.unread_bytes
        self._buf.clear()
        self._read_pos = 0
        return dropped

    def _maybe_compact(self) -> bool:
        if self._read_pos == len(self._buf):
            if len(self._buf) > 0:
                self._buf.clear()
                self._read_pos = 0
                self._compactions += 1
                return True
            return False
        if self._read_pos >= self._compact_threshold:
            del self._buf[: self._read_pos]
            self._read_pos = 0
            self._compactions += 1
            return True
        return False


@dataclass
class _SessionSlot:
    session_id: str
    unit_id: str
    bound_policy_version: int
    state: SessionLifecycleState
    ring: BoundedByteRing
    assembler: IncrementalUtf8Assembler
    lock: threading.RLock
    total_bytes_ingested: int = 0
    last_checkpoint_bytes: int = -1
    last_checkpoint_chars: int = -1


class FurnaceStreamHub:
    """Manages multi-unit isolated boiler QA sessions, policy pinning, and bounded buffers.

    Each session carries its own reentrant lock so concurrent feeds for different
    boiler units never serialize on a hub-wide lock. The registry lock only guards
    the session map and the global buffer quota counters; slot state is mutated
    while holding the slot lock.
    """

    def __init__(
        self,
        store: BoilerAuditSqliteStore,
        config: StreamHubConfig | None = None,
    ) -> None:
        self._store = store
        self._config = config or StreamHubConfig()
        self._config.validate()
        self._registry_lock = threading.RLock()
        self._sessions: dict[str, _SessionSlot] = {}
        self._global_buffered_bytes = 0

    @property
    def config(self) -> StreamHubConfig:
        return self._config

    def open_session(
        self,
        unit_id: str,
        session_id: str | None = None,
    ) -> StreamSessionDescriptor:
        clean_unit = unit_id.strip()
        if not clean_unit:
            raise ValueError("unit_id must be non-empty")
        sid = (session_id or f"{clean_unit}-{uuid.uuid4().hex[:12]}").strip()
        with self._registry_lock:
            if sid in self._sessions:
                raise StreamHubError(f"session '{sid}' already exists")
            active_count = sum(
                1 for slot in self._sessions.values() if slot.state is SessionLifecycleState.OPEN
            )
            if active_count >= self._config.max_active_sessions:
                raise BackpressureQuotaError(
                    "active_sessions", active_count, 1, self._config.max_active_sessions
                )
            policy_version = self._store.get_current_policy_version()
            slot = _SessionSlot(
                session_id=sid,
                unit_id=clean_unit,
                bound_policy_version=policy_version,
                state=SessionLifecycleState.OPEN,
                ring=BoundedByteRing(
                    max_bytes=self._config.max_session_buffer_bytes,
                    compact_threshold=self._config.compact_threshold_bytes,
                ),
                assembler=IncrementalUtf8Assembler(
                    Utf8AssemblerConfig(strip_leading_bom=self._config.strip_leading_bom)
                ),
                lock=threading.RLock(),
            )
            self._sessions[sid] = slot
            self._store.upsert_checkpoint(
                session_id=sid,
                unit_id=clean_unit,
                bound_policy_version=policy_version,
                bytes_consumed=0,
                chars_consumed=0,
                status="open",
            )
            slot.last_checkpoint_bytes = 0
            slot.last_checkpoint_chars = 0
            return self._describe_slot(slot)

    def push_raw(self, session_id: str, chunk: bytes | bytearray | memoryview) -> int:
        view = memoryview(chunk)
        incoming = len(view)
        with self._registry_lock:
            slot = self._require_open_slot(session_id)
        with slot.lock:
            if incoming == 0:
                return 0
            with self._registry_lock:
                if self._global_buffered_bytes + incoming > self._config.global_buffer_quota_bytes:
                    raise BackpressureQuotaError(
                        "global",
                        self._global_buffered_bytes,
                        incoming,
                        self._config.global_buffer_quota_bytes,
                    )
                pushed = slot.ring.push(view)
                self._global_buffered_bytes += pushed
            slot.total_bytes_ingested += pushed
            return pushed

    def drain_session(self, session_id: str, max_bytes: int | None = None) -> IntakeChunkResult:
        with self._registry_lock:
            slot = self._require_slot(session_id)
        with slot.lock:
            if slot.state is SessionLifecycleState.CLOSED:
                raise SessionClosedError(f"session '{session_id}' is closed")
            raw, compacted = slot.ring.drain(max_bytes=max_bytes)
            if raw:
                with self._registry_lock:
                    self._global_buffered_bytes = max(0, self._global_buffered_bytes - len(raw))
            batch = (
                slot.assembler.feed(raw)
                if raw
                else AssemblerBatch(
                    text="",
                    chars=(),
                    anomalies=(),
                    bom_stripped=False,
                    bytes_consumed=0,
                    pending_bytes=slot.assembler.pending_bytes,
                )
            )
            self._maybe_checkpoint(slot, force=False)
            return IntakeChunkResult(
                session_id=slot.session_id,
                unit_id=slot.unit_id,
                bound_policy_version=slot.bound_policy_version,
                batch=batch,
                buffered_bytes_after=slot.ring.unread_bytes,
                total_bytes_ingested=slot.total_bytes_ingested,
                compacted=compacted,
            )

    def ingest_chunk(
        self,
        session_id: str,
        chunk: bytes | bytearray | memoryview,
    ) -> IntakeChunkResult:
        # Acquire the slot lock once for the whole push+drain so concurrent feeds
        # for one session stay ordered while other sessions remain fully parallel.
        with self._registry_lock:
            slot = self._require_open_slot(session_id)
        with slot.lock:
            view = memoryview(chunk)
            incoming = len(view)
            if incoming:
                with self._registry_lock:
                    if self._global_buffered_bytes + incoming > self._config.global_buffer_quota_bytes:
                        raise BackpressureQuotaError(
                            "global",
                            self._global_buffered_bytes,
                            incoming,
                            self._config.global_buffer_quota_bytes,
                        )
                    pushed = slot.ring.push(view)
                    self._global_buffered_bytes += pushed
                slot.total_bytes_ingested += pushed
            raw, compacted = slot.ring.drain()
            if raw:
                with self._registry_lock:
                    self._global_buffered_bytes = max(0, self._global_buffered_bytes - len(raw))
            batch = slot.assembler.feed(raw) if raw else AssemblerBatch(
                text="",
                chars=(),
                anomalies=(),
                bom_stripped=False,
                bytes_consumed=0,
                pending_bytes=slot.assembler.pending_bytes,
            )
            self._maybe_checkpoint(slot, force=False)
            return IntakeChunkResult(
                session_id=slot.session_id,
                unit_id=slot.unit_id,
                bound_policy_version=slot.bound_policy_version,
                batch=batch,
                buffered_bytes_after=slot.ring.unread_bytes,
                total_bytes_ingested=slot.total_bytes_ingested,
                compacted=compacted,
            )

    def finalize_session(self, session_id: str) -> IntakeChunkResult:
        with self._registry_lock:
            slot = self._require_slot(session_id)
        with slot.lock:
            if slot.state is SessionLifecycleState.CLOSED:
                raise SessionClosedError(f"session '{session_id}' is closed")
            raw, compacted = slot.ring.drain()
            if raw:
                with self._registry_lock:
                    self._global_buffered_bytes = max(0, self._global_buffered_bytes - len(raw))
            feed_batch = slot.assembler.feed(raw) if raw else None
            fin_batch = slot.assembler.finalize()
            if feed_batch is not None:
                merged_batch = AssemblerBatch(
                    text=feed_batch.text + fin_batch.text,
                    chars=feed_batch.chars + fin_batch.chars,
                    anomalies=feed_batch.anomalies + fin_batch.anomalies,
                    bom_stripped=feed_batch.bom_stripped or fin_batch.bom_stripped,
                    bytes_consumed=feed_batch.bytes_consumed,
                    pending_bytes=0,
                )
            else:
                merged_batch = fin_batch

            if slot.state is SessionLifecycleState.OPEN:
                slot.state = SessionLifecycleState.FINALIZED
            self._maybe_checkpoint(slot, force=True)
            return IntakeChunkResult(
                session_id=slot.session_id,
                unit_id=slot.unit_id,
                bound_policy_version=slot.bound_policy_version,
                batch=merged_batch,
                buffered_bytes_after=slot.ring.unread_bytes,
                total_bytes_ingested=slot.total_bytes_ingested,
                compacted=compacted,
            )

    def invalidate_stale_sessions(self, live_policy_version: int) -> list[str]:
        """Mark every open session pinned to an older policy as invalidated.

        Residual buffered bytes are preserved in the slot (not dropped) so the
        coordinator can drain them through the full pipeline and persist any
        unclosed frames to the quarantine ledger before the session is closed.
        """
        with self._registry_lock:
            targets = [
                slot
                for slot in self._sessions.values()
                if slot.state is SessionLifecycleState.OPEN
                and slot.bound_policy_version != live_policy_version
            ]
        invalidated: list[str] = []
        for slot in targets:
            with slot.lock:
                if (
                    slot.state is SessionLifecycleState.OPEN
                    and slot.bound_policy_version != live_policy_version
                ):
                    slot.state = SessionLifecycleState.INVALIDATED
                    self._maybe_checkpoint(slot, force=True, status="stale_invalidated")
                    invalidated.append(slot.session_id)
        return invalidated

    def drain_residual(self, session_id: str) -> IntakeChunkResult:
        """Drain any remaining buffered bytes (used when abandoning a cut session).

        Unlike ``finalize_session`` this never flips lifecycle state and does not
        call the assembler's EOF finalizer; it simply hands residual bytes to the
        assembler so the coordinator can run lexer/FSM fault handling on them.
        """
        with self._registry_lock:
            slot = self._require_slot(session_id)
        with slot.lock:
            raw, compacted = slot.ring.drain()
            if raw:
                with self._registry_lock:
                    self._global_buffered_bytes = max(0, self._global_buffered_bytes - len(raw))
            batch = (
                slot.assembler.feed(raw)
                if raw
                else AssemblerBatch(
                    text="",
                    chars=(),
                    anomalies=(),
                    bom_stripped=False,
                    bytes_consumed=0,
                    pending_bytes=slot.assembler.pending_bytes,
                )
            )
            self._maybe_checkpoint(slot, force=True)
            return IntakeChunkResult(
                session_id=slot.session_id,
                unit_id=slot.unit_id,
                bound_policy_version=slot.bound_policy_version,
                batch=batch,
                buffered_bytes_after=slot.ring.unread_bytes,
                total_bytes_ingested=slot.total_bytes_ingested,
                compacted=compacted,
            )

    def close_session(self, session_id: str) -> None:
        with self._registry_lock:
            slot = self._require_slot(session_id)
        with slot.lock:
            dropped = slot.ring.clear()
            if dropped:
                with self._registry_lock:
                    self._global_buffered_bytes = max(0, self._global_buffered_bytes - dropped)
            slot.state = SessionLifecycleState.CLOSED
            self._maybe_checkpoint(slot, force=True, status="closed")

    def get_session(self, session_id: str) -> StreamSessionDescriptor:
        with self._registry_lock:
            slot = self._require_slot(session_id)
        with slot.lock:
            return self._describe_slot(slot)

    def list_sessions(self, unit_id: str | None = None) -> list[StreamSessionDescriptor]:
        with self._registry_lock:
            slots = list(self._sessions.values())
        results: list[StreamSessionDescriptor] = []
        for slot in slots:
            if unit_id is not None and slot.unit_id != unit_id:
                continue
            with slot.lock:
                results.append(self._describe_slot(slot))
        return results

    def memory_stats(self) -> dict[str, int]:
        with self._registry_lock:
            active = sum(
                1 for slot in self._sessions.values() if slot.state is SessionLifecycleState.OPEN
            )
            return {
                "active_sessions": active,
                "total_sessions": len(self._sessions),
                "global_buffered_bytes": self._global_buffered_bytes,
                "global_buffer_quota_bytes": self._config.global_buffer_quota_bytes,
            }

    def _maybe_checkpoint(
        self,
        slot: _SessionSlot,
        *,
        force: bool,
        status: str | None = None,
    ) -> None:
        bytes_consumed = slot.assembler.byte_offset
        chars_consumed = slot.assembler.char_offset
        if not force and (
            bytes_consumed - slot.last_checkpoint_bytes
            < self._config.checkpoint_min_interval_bytes
        ):
            return
        if (
            not force
            and bytes_consumed == slot.last_checkpoint_bytes
            and chars_consumed == slot.last_checkpoint_chars
        ):
            return
        self._store.upsert_checkpoint(
            session_id=slot.session_id,
            unit_id=slot.unit_id,
            bound_policy_version=slot.bound_policy_version,
            bytes_consumed=bytes_consumed,
            chars_consumed=chars_consumed,
            status=status if status is not None else slot.state.value,
        )
        slot.last_checkpoint_bytes = bytes_consumed
        slot.last_checkpoint_chars = chars_consumed

    def _require_slot(self, session_id: str) -> _SessionSlot:
        slot = self._sessions.get(session_id)
        if slot is None:
            raise SessionNotFoundError(f"session '{session_id}' does not exist")
        return slot

    def _require_open_slot(self, session_id: str) -> _SessionSlot:
        slot = self._require_slot(session_id)
        if slot.state is not SessionLifecycleState.OPEN:
            raise SessionClosedError(
                f"session '{session_id}' is in state '{slot.state.value}' and cannot accept new chunks"
            )
        return slot

    @staticmethod
    def _describe_slot(slot: _SessionSlot) -> StreamSessionDescriptor:
        return StreamSessionDescriptor(
            session_id=slot.session_id,
            unit_id=slot.unit_id,
            bound_policy_version=slot.bound_policy_version,
            state=slot.state,
            buffered_bytes=slot.ring.unread_bytes,
            total_bytes_ingested=slot.total_bytes_ingested,
            total_chars_assembled=slot.assembler.char_offset,
            peak_buffered_bytes=slot.ring.peak_unread_bytes,
            compaction_count=slot.ring.compaction_count,
            bom_stripped=slot.assembler.bom_stripped,
        )
