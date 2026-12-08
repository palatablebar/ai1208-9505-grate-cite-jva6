"""Probe: current multi-unit concurrency behavior with 16-byte shards."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator  # noqa: E402


def build_stream(units: int, frames_per_unit: int) -> dict[str, bytes]:
    streams: dict[str, bytes] = {}
    for u in range(units):
        unit = f"G{u+1}"
        parts: list[bytes] = []
        for idx in range(frames_per_unit):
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
        streams[unit] = b"".join(parts)
    return streams


def shard(data: bytes, size: int) -> list[bytes]:
    if size <= 0:
        return [data]
    return [data[i : i + size] for i in range(0, len(data), size)]


def main() -> None:
    frames_per_unit = 120
    results = []
    for units in (1, 2, 4, 8):
        for shard_size in (16, 0):
            with tempfile.TemporaryDirectory(prefix="probe_") as tmp:
                coord = GrateBoilerCiteCoordinator(tmp)
                try:
                    streams = build_stream(units, frames_per_unit)
                    sessions = {
                        unit: coord.open_session(unit, session_id=f"s-{unit}").session_id
                        for unit in streams
                    }
                    total_bytes = sum(len(v) for v in streams.values())
                    latencies: list[float] = []
                    lat_lock = threading.Lock()

                    def worker(unit: str) -> None:
                        sid = sessions[unit]
                        chunks = shard(streams[unit], shard_size)
                        local: list[float] = []
                        for i, ch in enumerate(chunks):
                            t0 = time.perf_counter()
                            coord.feed_chunk(sid, ch, finalize=(i == len(chunks) - 1))
                            local.append((time.perf_counter() - t0) * 1000.0)
                        with lat_lock:
                            latencies.extend(local)

                    workers = [threading.Thread(target=worker, args=(u,)) for u in streams]
                    tracemalloc.start()
                    t0 = time.perf_counter()
                    for w in workers:
                        w.start()
                    for w in workers:
                        w.join()
                    elapsed = time.perf_counter() - t0
                    _, peak = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                    latencies.sort()
                    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
                    total_frames = units * frames_per_unit
                    results.append(
                        {
                            "units": units,
                            "shard": "16B" if shard_size == 16 else "whole",
                            "elapsed_s": round(elapsed, 4),
                            "total_fps": round(total_frames / elapsed, 1),
                            "p95_chunk_ms": round(p95, 4),
                            "peak_kib": round(peak / 1024, 1),
                        }
                    )
                finally:
                    coord.close()
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
