from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from grate_boiler_cite.coordinator import (
    GrateBoilerCiteCoordinator,
    default_data_dir,
    run_benchmark,
    run_demo_workflow,
    run_fuzz_suite,
)
from grate_boiler_cite.concurrency_benchmark import run_concurrency_benchmark
from grate_boiler_cite.fault_replay import run_fault_replay
from grate_boiler_cite.http_api import create_http_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grate_boiler_cite",
        description="Grate incinerator combustion QA citation stream parser and revoked SOP blocker.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_demo = subparsers.add_parser("demo", help="Run end-to-end combustion regulation QA stream demo")
    p_demo.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    p_bench = subparsers.add_parser("bench", help="Benchmark throughput, P95 latency, and peak memory")
    p_bench.add_argument("--items", type=int, default=600, help="Number of mixed citation/adjustment frames")
    p_bench.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    p_fuzz = subparsers.add_parser("fuzz", help="Run randomized arbitrary-split equivalence and fault fuzz suite")
    p_fuzz.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed")
    p_fuzz.add_argument("--iterations", type=int, default=40, help="Number of randomized stream iterations")
    p_fuzz.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    p_cbench = subparsers.add_parser(
        "cbench",
        help="Multi-unit concurrency benchmark (thread + process scaling, tail latency, memory bound)",
    )
    p_cbench.add_argument("--units", type=int, default=8, help="Largest unit count to sweep (1,2,4,...)")
    p_cbench.add_argument("--frames", type=int, default=120, help="Frames streamed per unit")
    p_cbench.add_argument("--shard-bytes", type=int, default=16, help="Wire shard size in bytes")
    p_cbench.add_argument(
        "--mode",
        choices=("all", "thread", "process"),
        default="all",
        help="Execution mode: in-process threads, process pool, or both",
    )
    p_cbench.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    p_replay = subparsers.add_parser(
        "replay",
        help="Deterministic fault replay proving unclosed-frame quarantine on cutover/stream cut",
    )
    p_replay.add_argument("--seed", type=int, default=2026, help="Deterministic PRNG seed")
    p_replay.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    p_serve = subparsers.add_parser("serve", help="Start standard-library ThreadingHTTPServer API")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind TCP port")
    p_serve.add_argument("--data-dir", default=None, help="Directory for SQLite WAL runtime storage")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = args.data_dir or str(default_data_dir())

    if args.command == "demo":
        result = run_demo_workflow(data_dir=data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "bench":
        result = run_benchmark(items=args.items, data_dir=data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "fuzz":
        result = run_fuzz_suite(seed=args.seed, iterations=args.iterations, data_dir=data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "cbench":
        sweep: list[int] = []
        n = 1
        while n <= max(1, args.units):
            sweep.append(n)
            n *= 2
        if sweep[-1] != max(1, args.units):
            sweep.append(max(1, args.units))
        modes = ("thread", "process") if args.mode == "all" else (args.mode,)
        result = run_concurrency_benchmark(
            units_sequence=tuple(sweep),
            frames_per_unit=args.frames,
            shard_size=args.shard_bytes,
            data_dir=data_dir,
            modes=modes,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "replay":
        result = run_fault_replay(seed=args.seed, data_dir=data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "serve":
        coord = GrateBoilerCiteCoordinator(data_dir=data_dir)
        server = create_http_server(coord, host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            coord.close()
        return 0

    parser.error(f"unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
