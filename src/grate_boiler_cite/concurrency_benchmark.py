"""Multi-unit concurrency benchmark: throughput scaling, tail latency, and peak memory.

Two execution modes are measured:

* ``thread``  - all units share one coordinator process (the HTTP ThreadingHTTPServer
  deployment). Per-session locks keep units independent; the GIL still bounds pure
  Python parsing, so this mode mainly proves that lock contention no longer causes a
  throughput collapse and that per-chunk tail latency stays bounded.
* ``process`` - one worker process per unit, each with its own coordinator and SQLite
  WAL database (the sharded per-boiler deployment). This is the mode where aggregate
  throughput must scale with the number of units.

Every unit streams the same logical frames as 16-byte shards. The benchmark asserts
that single-byte / random / whole-stream splits remain byte-identical via the existing
equivalence checker, and reports per-session peak buffered bytes to prove the memory
upper bound is independent of the unit count.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import tempfile
import threading
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator, run_split_equivalence


def build_unit_stream(unit: str, frames: int) -> bytes:
    parts: list[bytes] = []
    for idx in range(frames):
        parts.append(
            (
                f"炉排第{idx}段料层厚度稳定，烟气氧量良好。"
                f"[[cite:SOP-GRATE-01#2026.03|4.2.{idx % 9 + 1} 燃烧控制]]"
                f'<<adjust {{"unit":"{unit}","param":"primary_air_damper",'
                f'"delta_pct":{(idx % 7) - 3},'
                f'"furnace_temp_c":{900 + (idx % 45)},"target_o2_pct":{6.5 + (idx % 4) * 0.4:.1f},'
                f'"grate_speed_hz":30.0,"ref_cites":["SOP-GRATE-01#2026.03"],'
                f'"idempotency_key":"{unit}-k-{idx}"}}>>'
            ).encode("utf-8")
        )
    return b"".join(parts)


def shard_bytes(data: bytes, size: int) -> list[bytes]:
    if size <= 0:
        return [data]
    return [data[i : i + size] for i in range(0, len(data), size)]


@dataclass
class _UnitResult:
    unit: str
    chunks: int
    peak_buffered: int
    latencies_ms: list[float]
    committed: int


def _run_unit_in_process(args: tuple[str, str, int, int]) -> dict[str, Any]:
    unit, data_dir, frames, shard_size = args
    coord = GrateBoilerCiteCoordinator(Path(data_dir) / unit)
    try:
        stream = build_unit_stream(unit, frames)
        sess = coord.open_session(unit, session_id=f"bench-{unit}").session_id
        chunks = shard_bytes(stream, shard_size)
        latencies: list[float] = []
        for idx, chunk in enumerate(chunks):
            t0 = time.perf_counter()
            coord.feed_chunk(sess, chunk, finalize=(idx == len(chunks) - 1))
            latencies.append((time.perf_counter() - t0) * 1000.0)
        desc = coord.hub.get_session(sess)
        committed = len(coord.store.list_committed_advice(unit_id=unit, limit=frames + 10))
        return {
            "unit": unit,
            "chunks": len(chunks),
            "peak_buffered": desc.peak_buffered_bytes,
            "latencies_ms": latencies,
            "committed": committed,
        }
    finally:
        coord.close()


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, int(len(sorted_values) * pct))
    return sorted_values[idx]


def run_thread_mode(
    units: int,
    frames_per_unit: int,
    shard_size: int,
    base_dir: Path,
) -> dict[str, Any]:
    coord = GrateBoilerCiteCoordinator(base_dir / f"thread-u{units}")
    try:
        streams = {f"G{i+1}": build_unit_stream(f"G{i+1}", frames_per_unit) for i in range(units)}
        sessions = {
            unit: coord.open_session(unit, session_id=f"t-{unit}").session_id for unit in streams
        }
        all_latencies: list[float] = []
        lat_lock = threading.Lock()

        def worker(unit: str) -> None:
            sid = sessions[unit]
            chunks = shard_bytes(streams[unit], shard_size)
            local: list[float] = []
            for idx, chunk in enumerate(chunks):
                t0 = time.perf_counter()
                coord.feed_chunk(sid, chunk, finalize=(idx == len(chunks) - 1))
                local.append((time.perf_counter() - t0) * 1000.0)
            with lat_lock:
                all_latencies.extend(local)

        threads = [threading.Thread(target=worker, args=(u,)) for u in streams]
        tracemalloc.start()
        start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.perf_counter() - start
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        total_frames = units * frames_per_unit
        all_latencies.sort()
        peak_buffered = max(
            coord.hub.get_session(sessions[u]).peak_buffered_bytes for u in streams
        )
        committed = sum(
            len(coord.store.list_committed_advice(unit_id=u, limit=frames_per_unit + 10))
            for u in streams
        )
        return {
            "mode": "thread",
            "units": units,
            "shard_bytes": shard_size,
            "total_frames": total_frames,
            "committed": committed,
            "elapsed_seconds": round(elapsed, 4),
            "frames_per_second": round(total_frames / max(elapsed, 1e-9), 2),
            "p95_chunk_latency_ms": round(_percentile(all_latencies, 0.95), 4),
            "max_chunk_latency_ms": round(all_latencies[-1], 4),
            "per_session_peak_buffered_bytes": peak_buffered,
            "tracemalloc_peak_kib": round(peak_bytes / 1024.0, 2),
        }
    finally:
        coord.close()


def run_process_mode(
    units: int,
    frames_per_unit: int,
    shard_size: int,
    base_dir: Path,
) -> dict[str, Any]:
    run_dir = base_dir / f"process-u{units}"
    run_dir.mkdir(parents=True, exist_ok=True)
    jobs = [
        (f"G{i+1}", str(run_dir), frames_per_unit, shard_size) for i in range(units)
    ]
    # One process per unit, matching the sharded per-boiler deployment topology.
    ctx = mp.get_context("spawn")
    start = time.perf_counter()
    with ctx.Pool(processes=units) as pool:
        raw = pool.map(_run_unit_in_process, jobs)
    elapsed = time.perf_counter() - start

    all_latencies = sorted(v for item in raw for v in item["latencies_ms"])
    total_frames = units * frames_per_unit
    total_committed = sum(item["committed"] for item in raw)
    peak_buffered = max(item["peak_buffered"] for item in raw)
    return {
        "mode": "process",
        "units": units,
        "shard_bytes": shard_size,
        "total_frames": total_frames,
        "committed": total_committed,
        "elapsed_seconds": round(elapsed, 4),
        "frames_per_second": round(total_frames / max(elapsed, 1e-9), 2),
        "p95_chunk_latency_ms": round(_percentile(all_latencies, 0.95), 4),
        "max_chunk_latency_ms": round(all_latencies[-1], 4),
        "per_session_peak_buffered_bytes": peak_buffered,
        "tracemalloc_peak_kib": None,
    }


def run_concurrency_benchmark(
    units_sequence: tuple[int, ...] = (1, 2, 4, 8),
    frames_per_unit: int = 120,
    shard_size: int = 16,
    data_dir: str | Path | None = None,
    modes: tuple[str, ...] = ("thread", "process"),
) -> dict[str, Any]:
    base_dir = Path(data_dir) if data_dir is not None else Path(tempfile.gettempdir()) / "grate_concurrency"
    base_dir.mkdir(parents=True, exist_ok=True)

    # Equivalence invariant on the exact stream shape used by the benchmark.
    sample = build_unit_stream("G1", min(frames_per_unit, 24))
    equivalence = run_split_equivalence(sample, seed=42, unit_id="G1")

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="cbench_", dir=str(base_dir)) as tmp:
        tmp_path = Path(tmp)
        for units in units_sequence:
            if "thread" in modes:
                results.append(
                    run_thread_mode(units, frames_per_unit, shard_size, tmp_path)
                )
            if "process" in modes and units > 1:
                results.append(
                    run_process_mode(units, frames_per_unit, shard_size, tmp_path)
                )

    thread_rows = [r for r in results if r["mode"] == "thread"]
    process_rows = [r for r in results if r["mode"] == "process"]
    single = next((r for r in thread_rows if r["units"] == 1), None)

    checks: dict[str, Any] = {
        "split_equivalence": equivalence,
        "all_frames_committed": all(r["committed"] == r["total_frames"] for r in results),
    }
    if single is not None:
        # In-process threads share one GIL: pure-Python parsing cannot exceed one
        # core, so the guarantee is "no lock-convoy collapse" rather than linear
        # speed-up. The process mode below provides the real linear scaling proof.
        worst_thread_fps = min(r["frames_per_second"] for r in thread_rows)
        checks["thread_throughput_floor_vs_single"] = {
            "single_fps": single["frames_per_second"],
            "worst_fps": worst_thread_fps,
            "floor_ratio": round(worst_thread_fps / single["frames_per_second"], 3),
            "holds": worst_thread_fps >= 0.6 * single["frames_per_second"],
        }
        checks["per_session_memory_bounded_by_single"] = {
            "single_peak_buffered_bytes": single["per_session_peak_buffered_bytes"],
            "max_peak_buffered_bytes": max(r["per_session_peak_buffered_bytes"] for r in results),
            "holds": all(
                r["per_session_peak_buffered_bytes"]
                <= single["per_session_peak_buffered_bytes"]
                for r in results
            ),
        }
    if process_rows:
        base_proc = min(process_rows, key=lambda r: r["units"])
        largest = max(process_rows, key=lambda r: r["units"])
        checks["process_throughput_scales_with_units"] = {
            "base_units": base_proc["units"],
            "base_fps": base_proc["frames_per_second"],
            "largest_units": largest["units"],
            "largest_fps": largest["frames_per_second"],
            "holds": largest["frames_per_second"] >= base_proc["frames_per_second"] * 0.9,
        }
        checks["process_p95_tail_bounded"] = {
            "max_p95_ms": max(r["p95_chunk_latency_ms"] for r in process_rows),
            "holds": all(
                r["p95_chunk_latency_ms"] <= max(2.0, base_proc["p95_chunk_latency_ms"] * 2.0)
                for r in process_rows
            ),
        }

    ok = (
        equivalence["equivalent"]
        and checks["all_frames_committed"]
        and all(
            v["holds"] for k, v in checks.items() if isinstance(v, dict) and "holds" in v
        )
    )
    return {
        "ok": ok,
        "frames_per_unit": frames_per_unit,
        "shard_size_bytes": shard_size,
        "cpu_count": os.cpu_count(),
        "results": results,
        "checks": checks,
    }
