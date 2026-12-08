from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grate_boiler_cite.cli import main as cli_main
from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator, run_split_equivalence
from grate_boiler_cite.http_api import create_http_server


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_cli_http_")
        self._data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_outputs_ok_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo", "--data-dir", str(self._data_dir)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["split_equivalence"]["equivalent"])
        self.assertEqual(len(payload["committed_advice"]), 1)
        self.assertGreaterEqual(payload["quarantine_summary"]["total_count"], 2)

    def test_cli_bench_completes_fast_with_metrics(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["bench", "--items", "120", "--data-dir", str(self._data_dir)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["committed_advice"], 120)
        self.assertLess(payload["elapsed_seconds"], 5.0)
        self.assertGreater(payload["frames_per_second"], 0.0)
        self.assertGreater(payload["peak_memory_kib"], 0.0)

    def test_fuzz_arbitrary_split_equivalence(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["fuzz", "--seed", "77", "--iterations", "12", "--data-dir", str(self._data_dir)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["failures"], [])
        self.assertGreater(payload["total_advice_verified"], 0)
        self.assertGreater(payload["total_quarantined_fragments"], 0)

    def test_split_equivalence_with_bom_emoji_and_invalid_bytes(self) -> None:
        stream = (
            b"\xef\xbb\xbf"
            + "炉膛火焰🔥正常，".encode("utf-8")
            + b"\x80"
            + "[[cite:SOP-GRATE-01#2026.03|4.2 稳燃条款]]".encode("utf-8")
            + '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":3.0,'
            '"furnace_temp_c":"925.5","target_o2_pct":7.1,"ref_cites":["SOP-GRATE-01#2026.03"],'
            '"idempotency_key":"eq-bom-1","remark":"保持>>850℃"}>>'.encode("utf-8")
        )
        res = run_split_equivalence(stream, seed=19, unit_id="G1")
        self.assertTrue(res["equivalent"])
        self.assertEqual(res["advice_count"], 1)
        self.assertEqual(res["quarantine_count"], 1)

    def test_live_http_server_healthz_routes_sessions_and_advice_endpoints(self) -> None:
        coord = GrateBoilerCiteCoordinator(self._data_dir / "http_srv")
        server = create_http_server(coord, host="127.0.0.1", port=0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, health = _http_json(f"{base}/healthz")
            self.assertEqual(st, 200)
            self.assertTrue(health["ok"])
            self.assertEqual(health["policy_version"], 1)

            st, routes = _http_json(f"{base}/routes")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(routes["routes"]), 6)

            st, created = _http_json(
                f"{base}/api/v1/sessions",
                method="POST",
                payload={"unit_id": "G1", "session_id": "http-g1"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(created["session"]["bound_policy_version"], 1)

            raw_chunk = (
                "炉温910℃正常[[cite:SOP-GRATE-01#2026.03|稳燃]]"
                '<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":4.0,'
                '"furnace_temp_c":910.0,"target_o2_pct":7.0,'
                '"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"http-k1"}>>'
            ).encode("utf-8")
            st, feed1 = _http_json(
                f"{base}/api/v1/sessions/http-g1/chunks",
                method="POST",
                payload={"chunk_b64": base64.b64encode(raw_chunk[:31]).decode("ascii"), "finalize": False},
            )
            self.assertEqual(st, 200)
            self.assertIn("炉温", feed1["early_narrative"])

            st, feed2 = _http_json(
                f"{base}/api/v1/sessions/http-g1/chunks",
                method="POST",
                payload={"chunk_b64": base64.b64encode(raw_chunk[31:]).decode("ascii"), "finalize": True},
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(feed2["committed_advice"]), 1)

            st, advice_list = _http_json(f"{base}/api/v1/advice?unit=G1")
            self.assertEqual(st, 200)
            self.assertEqual(advice_list["count"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            coord.close()

    def test_live_http_policy_revoke_conflict_and_rollback(self) -> None:
        coord = GrateBoilerCiteCoordinator(self._data_dir / "http_policy")
        server = create_http_server(coord, host="127.0.0.1", port=0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, pol = _http_json(f"{base}/api/v1/policy")
            self.assertEqual(st, 200)
            self.assertEqual(pol["policy"]["policy_version"], 1)

            st, _ = _http_json(
                f"{base}/api/v1/sessions",
                method="POST",
                payload={"unit_id": "G2", "session_id": "http-stale"},
            )
            self.assertEqual(st, 201)

            st, _ = _http_json(
                f"{base}/api/v1/sessions/http-stale/chunks",
                method="POST",
                payload={
                    "text": (
                        '<<adjust {"unit":"G2","param":"secondary_air_damper","delta_pct":2.0,'
                        '"furnace_temp_c":920.0,"target_o2_pct":7.0,'
                        '"ref_cites":["SOP-GRATE-02#2026.02"],"idempotency_key":"stale-http-1"}>>'
                    ),
                    "stage_adjustments": True,
                },
            )
            self.assertEqual(st, 200)

            st, revoked = _http_json(
                f"{base}/api/v1/policy/revoke",
                method="POST",
                payload={
                    "expected_version": 1,
                    "doc_id": "SOP-GRATE-02",
                    "revision": "2026.02",
                    "reason": "retired via api",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(revoked["policy"]["policy_version"], 2)
            self.assertIn("http-stale", revoked["invalidated_sessions"])

            st_conflict, err_body = _http_json(
                f"{base}/api/v1/policy/revoke",
                method="POST",
                payload={
                    "expected_version": 1,
                    "doc_id": "SOP-GRATE-01",
                    "revision": "2026.03",
                    "reason": "stale cas",
                },
            )
            self.assertEqual(st_conflict, 409)
            self.assertEqual(err_body["error_code"], "VERSION_CONFLICT")

            st_rb, rb = _http_json(
                f"{base}/api/v1/policy/rollback",
                method="POST",
                payload={"expected_version": 2, "target_version": 1, "note": "restore v1"},
            )
            self.assertEqual(st_rb, 200)
            self.assertEqual(rb["policy"]["policy_version"], 3)

            st_q, q_list = _http_json(f"{base}/api/v1/quarantine?session_id=http-stale")
            self.assertEqual(st_q, 200)
            reason_codes = {item["reason_code"] for item in q_list["items"]}
            # Staged adjustment evicted as stale plus the abandonment marker that
            # guarantees the cut session leaves a traceable quarantine record.
            self.assertIn("STALE_POLICY_VERSION", reason_codes)
            self.assertIn("SESSION_ABANDONED", reason_codes)
            self.assertEqual(q_list["summary"]["total_count"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            coord.close()

    def test_http_abandon_endpoint_persists_unclosed_frame(self) -> None:
        coord = GrateBoilerCiteCoordinator(self._data_dir / "http_abandon")
        server = create_http_server(coord, host="127.0.0.1", port=0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, created = _http_json(
                f"{base}/api/v1/sessions",
                method="POST",
                payload={"unit_id": "G1", "session_id": "http-cut"},
            )
            self.assertEqual(st, 201)
            st, _ = _http_json(
                f"{base}/api/v1/sessions/http-cut/chunks",
                method="POST",
                payload={"text": "[[cite:SOP-GRATE-01#2026.03|HTTP断流未闭合"},
            )
            self.assertEqual(st, 200)
            st, abandoned = _http_json(
                f"{base}/api/v1/sessions/http-cut/abandon",
                method="POST",
                payload={"reason": "client disconnected"},
            )
            self.assertEqual(st, 200)
            codes = {q["reason_code"] for q in abandoned["quarantined"]}
            self.assertIn("TRUNCATED_EOF_FRAME", codes)
            self.assertIn("SESSION_ABANDONED", codes)

            st_q, q_list = _http_json(f"{base}/api/v1/quarantine?session_id=http-cut")
            self.assertEqual(st_q, 200)
            self.assertGreaterEqual(q_list["summary"]["total_count"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            coord.close()


if __name__ == "__main__":
    unittest.main()
