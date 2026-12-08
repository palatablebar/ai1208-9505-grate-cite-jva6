from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from grate_boiler_cite.boiler_audit_sqlite.contracts import (
    AuditStoreError,
    CommittedAdviceRecord,
    PolicySnapshot,
    QuarantineLedgerRow,
    SessionCheckpoint,
    SopDocumentRecord,
    SopStatus,
    StaleSessionVersionError,
    VersionConflictError,
)


DEFAULT_SOPS: tuple[SopDocumentRecord, ...] = (
    SopDocumentRecord(
        doc_id="SOP-GRATE-01",
        revision="2026.03",
        title="生活垃圾焚烧炉排稳燃与一次风调节规程",
        status=SopStatus.ACTIVE,
        allowed_params=(
            "primary_air_damper",
            "secondary_air_damper",
            "grate_speed_hz",
            "feeder_stroke_mm",
            "bed_height_mm",
        ),
        revocation_reason="",
        updated_version=1,
    ),
    SopDocumentRecord(
        doc_id="SOP-GRATE-02",
        revision="2026.02",
        title="焚烧炉烟气氧量与二燃室温度控制规程",
        status=SopStatus.ACTIVE,
        allowed_params=(
            "primary_air_damper",
            "secondary_air_damper",
            "flue_recirc_valve",
        ),
        revocation_reason="",
        updated_version=1,
    ),
    SopDocumentRecord(
        doc_id="SOP-GRATE-01",
        revision="2024.11",
        title="旧版炉排超温压风应急规程（已废止）",
        status=SopStatus.REVOKED,
        allowed_params=(),
        revocation_reason="旧版允许炉膛温度低于850℃时压减一次风，违反GB 18485-2014稳燃要求",
        updated_version=1,
    ),
    SopDocumentRecord(
        doc_id="SOP-ASH-04",
        revision="2023.06",
        title="炉排急推排渣临时规程（已废止）",
        status=SopStatus.REVOKED,
        allowed_params=(),
        revocation_reason="已由SOP-GRATE-01#2026.03合并替代，禁止急推超限",
        updated_version=1,
    ),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class BoilerAuditSqliteStore:
    """SQLite WAL backing store for SOP versions, checkpoints, quarantine, and advice ledger."""

    def __init__(
        self,
        db_path: str | Path,
        seed_sops: Iterable[SopDocumentRecord] | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        # Version -> immutable policy snapshot cache. Hot streaming paths pin a
        # policy version and re-read its snapshot on every citation; caching the
        # parsed snapshot avoids a SQLite round-trip + JSON parse per frame while
        # remaining strictly consistent because snapshots are write-once rows.
        self._snapshot_cache: dict[int, PolicySnapshot] = {}
        self._current_version_cache: int | None = None
        self._configure_wal()
        self._init_schema()
        self._seed_initial_policy(tuple(seed_sops) if seed_sops is not None else DEFAULT_SOPS)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _configure_wal(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            # Keep transient materializations off disk to protect hot-path tail latency.
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-8000")

    def _init_schema(self) -> None:
        ddl = (
            """
            CREATE TABLE IF NOT EXISTS policy_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                current_version INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS policy_snapshots (
                version INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL,
                note TEXT NOT NULL,
                docs_json TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sop_catalog (
                doc_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                allowed_params_json TEXT NOT NULL,
                revocation_reason TEXT NOT NULL,
                updated_version INTEGER NOT NULL,
                PRIMARY KEY (doc_id, revision)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS stream_checkpoints (
                session_id TEXT PRIMARY KEY,
                unit_id TEXT NOT NULL,
                bound_policy_version INTEGER NOT NULL,
                bytes_consumed INTEGER NOT NULL,
                chars_consumed INTEGER NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS committed_advice (
                advice_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                unit_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                policy_version INTEGER NOT NULL,
                param TEXT NOT NULL,
                delta_pct REAL NOT NULL,
                furnace_temp_c REAL NOT NULL,
                target_o2_pct REAL NOT NULL,
                grate_speed_hz REAL,
                bed_height_mm REAL,
                ref_cites_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                committed_at TEXT NOT NULL,
                UNIQUE(unit_id, idempotency_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS quarantine_ledger (
                record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                unit_id TEXT NOT NULL,
                policy_version INTEGER NOT NULL,
                reason_code TEXT NOT NULL,
                byte_start INTEGER NOT NULL,
                byte_end INTEGER NOT NULL,
                char_start INTEGER NOT NULL,
                snippet TEXT NOT NULL,
                detail TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_quarantine_session ON quarantine_ledger(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_advice_unit ON committed_advice(unit_id, committed_at)",
        )
        with self._lock:
            for stmt in ddl:
                self._conn.execute(stmt)

    def _seed_initial_policy(self, docs: tuple[SopDocumentRecord, ...]) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT current_version FROM policy_state WHERE id = 1"
                ).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT")
                    return
                now = _utc_now()
                self._conn.execute(
                    "INSERT INTO policy_state (id, current_version, updated_at) VALUES (1, 1, ?)",
                    (now,),
                )
                for doc in docs:
                    self._upsert_catalog_row(doc, version=1)
                self._write_snapshot_locked(1, now, "initial_seed")
                self._current_version_cache = 1
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _upsert_catalog_row(self, doc: SopDocumentRecord, version: int) -> None:
        self._conn.execute(
            """
            INSERT INTO sop_catalog (
                doc_id, revision, title, status, allowed_params_json,
                revocation_reason, updated_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id, revision) DO UPDATE SET
                title = excluded.title,
                status = excluded.status,
                allowed_params_json = excluded.allowed_params_json,
                revocation_reason = excluded.revocation_reason,
                updated_version = excluded.updated_version
            """,
            (
                doc.doc_id,
                doc.revision,
                doc.title,
                doc.status.value,
                json.dumps(list(doc.allowed_params), ensure_ascii=False),
                doc.revocation_reason,
                version,
            ),
        )

    def _load_catalog_locked(self) -> tuple[SopDocumentRecord, ...]:
        rows = self._conn.execute(
            """
            SELECT doc_id, revision, title, status, allowed_params_json,
                   revocation_reason, updated_version
            FROM sop_catalog
            ORDER BY doc_id ASC, revision ASC
            """
        ).fetchall()
        result: list[SopDocumentRecord] = []
        for row in rows:
            result.append(
                SopDocumentRecord(
                    doc_id=row["doc_id"],
                    revision=row["revision"],
                    title=row["title"],
                    status=SopStatus(row["status"]),
                    allowed_params=tuple(json.loads(row["allowed_params_json"])),
                    revocation_reason=row["revocation_reason"],
                    updated_version=int(row["updated_version"]),
                )
            )
        return tuple(result)

    def _write_snapshot_locked(self, version: int, created_at: str, note: str) -> PolicySnapshot:
        docs = self._load_catalog_locked()
        payload = json.dumps([doc.to_dict() for doc in docs], ensure_ascii=False)
        self._conn.execute(
            "INSERT INTO policy_snapshots (version, created_at, note, docs_json) VALUES (?, ?, ?, ?)",
            (version, created_at, note, payload),
        )
        snapshot = PolicySnapshot(
            policy_version=version,
            created_at=created_at,
            note=note,
            documents=docs,
        )
        self._snapshot_cache[version] = snapshot
        return snapshot

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def get_current_policy_version(self) -> int:
        with self._lock:
            cached = self._current_version_cache
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT current_version FROM policy_state WHERE id = 1"
            ).fetchone()
            if row is None:
                raise AuditStoreError("policy_state row is missing")
            version = int(row["current_version"])
            self._current_version_cache = version
            return version

    def get_policy_snapshot(self, version: int | None = None) -> PolicySnapshot:
        with self._lock:
            target = version if version is not None else self.get_current_policy_version()
            cached = self._snapshot_cache.get(target)
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT version, created_at, note, docs_json FROM policy_snapshots WHERE version = ?",
                (target,),
            ).fetchone()
            if row is None:
                raise AuditStoreError(f"policy snapshot version {target} not found")
            raw_docs = json.loads(row["docs_json"])
            docs = tuple(SopDocumentRecord.from_dict(item) for item in raw_docs)
            snapshot = PolicySnapshot(
                policy_version=int(row["version"]),
                created_at=str(row["created_at"]),
                note=str(row["note"]),
                documents=docs,
            )
            self._snapshot_cache[target] = snapshot
            return snapshot

    def register_or_update_sop(
        self,
        expected_version: int,
        doc: SopDocumentRecord,
        note: str = "sop_update",
    ) -> PolicySnapshot:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur_row = self._conn.execute(
                    "SELECT current_version FROM policy_state WHERE id = 1"
                ).fetchone()
                actual = int(cur_row["current_version"])
                if actual != expected_version:
                    raise VersionConflictError(expected_version, actual)
                next_version = actual + 1
                now = _utc_now()
                self._upsert_catalog_row(doc, version=next_version)
                self._conn.execute(
                    "UPDATE policy_state SET current_version = ?, updated_at = ? WHERE id = 1",
                    (next_version, now),
                )
                snapshot = self._write_snapshot_locked(next_version, now, note)
                self._current_version_cache = next_version
                self._conn.execute("COMMIT")
                return snapshot
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def revoke_sop(
        self,
        expected_version: int,
        doc_id: str,
        revision: str,
        reason: str,
    ) -> PolicySnapshot:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur_row = self._conn.execute(
                    "SELECT current_version FROM policy_state WHERE id = 1"
                ).fetchone()
                actual = int(cur_row["current_version"])
                if actual != expected_version:
                    raise VersionConflictError(expected_version, actual)
                existing = self._conn.execute(
                    "SELECT title FROM sop_catalog WHERE doc_id = ? AND revision = ?",
                    (doc_id, revision),
                ).fetchone()
                title = str(existing["title"]) if existing else f"{doc_id}#{revision}"
                next_version = actual + 1
                now = _utc_now()
                revoked_doc = SopDocumentRecord(
                    doc_id=doc_id,
                    revision=revision,
                    title=title,
                    status=SopStatus.REVOKED,
                    allowed_params=(),
                    revocation_reason=reason,
                    updated_version=next_version,
                )
                self._upsert_catalog_row(revoked_doc, version=next_version)
                self._conn.execute(
                    "UPDATE policy_state SET current_version = ?, updated_at = ? WHERE id = 1",
                    (next_version, now),
                )
                snapshot = self._write_snapshot_locked(
                    next_version, now, f"revoke:{doc_id}#{revision}"
                )
                self._current_version_cache = next_version
                self._conn.execute("COMMIT")
                return snapshot
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def rollback_policy(
        self,
        expected_version: int,
        target_version: int,
        note: str = "",
    ) -> PolicySnapshot:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur_row = self._conn.execute(
                    "SELECT current_version FROM policy_state WHERE id = 1"
                ).fetchone()
                actual = int(cur_row["current_version"])
                if actual != expected_version:
                    raise VersionConflictError(expected_version, actual)
                snap_row = self._conn.execute(
                    "SELECT docs_json FROM policy_snapshots WHERE version = ?",
                    (target_version,),
                ).fetchone()
                if snap_row is None:
                    raise AuditStoreError(f"cannot rollback to missing version {target_version}")
                restored_docs = tuple(
                    SopDocumentRecord.from_dict(item)
                    for item in json.loads(snap_row["docs_json"])
                )
                next_version = actual + 1
                now = _utc_now()
                self._conn.execute("DELETE FROM sop_catalog")
                for doc in restored_docs:
                    self._upsert_catalog_row(doc, version=next_version)
                self._conn.execute(
                    "UPDATE policy_state SET current_version = ?, updated_at = ? WHERE id = 1",
                    (next_version, now),
                )
                rollback_note = note or f"rollback_to_v{target_version}"
                snapshot = self._write_snapshot_locked(next_version, now, rollback_note)
                self._current_version_cache = next_version
                self._conn.execute("COMMIT")
                return snapshot
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def upsert_checkpoint(
        self,
        session_id: str,
        unit_id: str,
        bound_policy_version: int,
        bytes_consumed: int,
        chars_consumed: int,
        status: str = "active",
    ) -> SessionCheckpoint:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO stream_checkpoints (
                    session_id, unit_id, bound_policy_version,
                    bytes_consumed, chars_consumed, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    bytes_consumed = excluded.bytes_consumed,
                    chars_consumed = excluded.chars_consumed,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (session_id, unit_id, bound_policy_version, bytes_consumed, chars_consumed, status, now),
            )
        return SessionCheckpoint(
            session_id=session_id,
            unit_id=unit_id,
            bound_policy_version=bound_policy_version,
            bytes_consumed=bytes_consumed,
            chars_consumed=chars_consumed,
            status=status,
            updated_at=now,
        )

    def get_checkpoint(self, session_id: str) -> SessionCheckpoint | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stream_checkpoints WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return SessionCheckpoint(
                session_id=row["session_id"],
                unit_id=row["unit_id"],
                bound_policy_version=int(row["bound_policy_version"]),
                bytes_consumed=int(row["bytes_consumed"]),
                chars_consumed=int(row["chars_consumed"]),
                status=row["status"],
                updated_at=row["updated_at"],
            )

    def commit_advice_atomic(
        self,
        *,
        session_id: str,
        unit_id: str,
        idempotency_key: str,
        bound_policy_version: int,
        param: str,
        delta_pct: float,
        furnace_temp_c: float,
        target_o2_pct: float,
        grate_speed_hz: float | None,
        bed_height_mm: float | None,
        ref_cites: tuple[str, ...],
    ) -> CommittedAdviceRecord:
        canonical = json.dumps(
            {
                "unit_id": unit_id,
                "param": param,
                "delta_pct": round(delta_pct, 6),
                "furnace_temp_c": round(furnace_temp_c, 4),
                "target_o2_pct": round(target_o2_pct, 4),
                "grate_speed_hz": None if grate_speed_hz is None else round(grate_speed_hz, 4),
                "bed_height_mm": None if bed_height_mm is None else round(bed_height_mm, 4),
                "ref_cites": list(ref_cites),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    """
                    SELECT * FROM committed_advice
                    WHERE unit_id = ? AND idempotency_key = ?
                    """,
                    (unit_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise AuditStoreError(
                            f"idempotency_key '{idempotency_key}' for unit '{unit_id}' reused with mismatched payload"
                        )
                    self._conn.execute("COMMIT")
                    return self._row_to_advice(existing, deduplicated=True)

                cur_row = self._conn.execute(
                    "SELECT current_version FROM policy_state WHERE id = 1"
                ).fetchone()
                active_version = int(cur_row["current_version"])
                if active_version != bound_policy_version:
                    raise StaleSessionVersionError(session_id, bound_policy_version, active_version)

                now = _utc_now()
                cursor = self._conn.execute(
                    """
                    INSERT INTO committed_advice (
                        session_id, unit_id, idempotency_key, policy_version,
                        param, delta_pct, furnace_temp_c, target_o2_pct,
                        grate_speed_hz, bed_height_mm, ref_cites_json,
                        payload_hash, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        unit_id,
                        idempotency_key,
                        bound_policy_version,
                        param,
                        delta_pct,
                        furnace_temp_c,
                        target_o2_pct,
                        grate_speed_hz,
                        bed_height_mm,
                        json.dumps(list(ref_cites), ensure_ascii=False),
                        payload_hash,
                        now,
                    ),
                )
                advice_id = int(cursor.lastrowid)
                self._conn.execute("COMMIT")
                return CommittedAdviceRecord(
                    advice_id=advice_id,
                    session_id=session_id,
                    unit_id=unit_id,
                    idempotency_key=idempotency_key,
                    policy_version=bound_policy_version,
                    param=param,
                    delta_pct=delta_pct,
                    furnace_temp_c=furnace_temp_c,
                    target_o2_pct=target_o2_pct,
                    grate_speed_hz=grate_speed_hz,
                    bed_height_mm=bed_height_mm,
                    ref_cites=ref_cites,
                    payload_hash=payload_hash,
                    committed_at=now,
                    deduplicated=False,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def append_quarantine(
        self,
        *,
        session_id: str,
        unit_id: str,
        policy_version: int,
        reason_code: str,
        byte_start: int,
        byte_end: int,
        char_start: int,
        snippet: str,
        detail: str,
    ) -> QuarantineLedgerRow:
        now = _utc_now()
        clipped = snippet[:240]
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO quarantine_ledger (
                    session_id, unit_id, policy_version, reason_code,
                    byte_start, byte_end, char_start, snippet, detail, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    unit_id,
                    policy_version,
                    reason_code,
                    byte_start,
                    byte_end,
                    char_start,
                    clipped,
                    detail,
                    now,
                ),
            )
            record_id = int(cursor.lastrowid)
        return QuarantineLedgerRow(
            record_id=record_id,
            session_id=session_id,
            unit_id=unit_id,
            policy_version=policy_version,
            reason_code=reason_code,
            byte_start=byte_start,
            byte_end=byte_end,
            char_start=char_start,
            snippet=clipped,
            detail=detail,
            recorded_at=now,
        )

    def list_committed_advice(
        self,
        unit_id: str | None = None,
        limit: int = 100,
    ) -> list[CommittedAdviceRecord]:
        with self._lock:
            if unit_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM committed_advice
                    WHERE unit_id = ?
                    ORDER BY advice_id ASC
                    LIMIT ?
                    """,
                    (unit_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM committed_advice ORDER BY advice_id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_advice(row, deduplicated=False) for row in rows]

    def list_quarantine(
        self,
        session_id: str | None = None,
        limit: int = 200,
    ) -> list[QuarantineLedgerRow]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM quarantine_ledger
                    WHERE session_id = ?
                    ORDER BY record_id ASC
                    LIMIT ?
                    """,
                    (session_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM quarantine_ledger ORDER BY record_id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            QuarantineLedgerRow(
                record_id=int(row["record_id"]),
                session_id=row["session_id"],
                unit_id=row["unit_id"],
                policy_version=int(row["policy_version"]),
                reason_code=row["reason_code"],
                byte_start=int(row["byte_start"]),
                byte_end=int(row["byte_end"]),
                char_start=int(row["char_start"]),
                snippet=row["snippet"],
                detail=row["detail"],
                recorded_at=row["recorded_at"],
            )
            for row in rows
        ]

    def count_quarantine_by_reason(self, session_id: str | None = None) -> dict[str, int]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    """
                    SELECT reason_code, COUNT(*) AS cnt
                    FROM quarantine_ledger
                    WHERE session_id = ?
                    GROUP BY reason_code
                    ORDER BY reason_code ASC
                    """,
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT reason_code, COUNT(*) AS cnt
                    FROM quarantine_ledger
                    GROUP BY reason_code
                    ORDER BY reason_code ASC
                    """
                ).fetchall()
        return {str(row["reason_code"]): int(row["cnt"]) for row in rows}

    def _row_to_advice(self, row: sqlite3.Row, *, deduplicated: bool) -> CommittedAdviceRecord:
        return CommittedAdviceRecord(
            advice_id=int(row["advice_id"]),
            session_id=row["session_id"],
            unit_id=row["unit_id"],
            idempotency_key=row["idempotency_key"],
            policy_version=int(row["policy_version"]),
            param=row["param"],
            delta_pct=float(row["delta_pct"]),
            furnace_temp_c=float(row["furnace_temp_c"]),
            target_o2_pct=float(row["target_o2_pct"]),
            grate_speed_hz=None if row["grate_speed_hz"] is None else float(row["grate_speed_hz"]),
            bed_height_mm=None if row["bed_height_mm"] is None else float(row["bed_height_mm"]),
            ref_cites=tuple(json.loads(row["ref_cites_json"])),
            payload_hash=row["payload_hash"],
            committed_at=row["committed_at"],
            deduplicated=deduplicated,
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
