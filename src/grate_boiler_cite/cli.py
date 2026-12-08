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
