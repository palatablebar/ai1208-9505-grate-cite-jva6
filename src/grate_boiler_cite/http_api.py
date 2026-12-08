from __future__ import annotations

import base64
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from grate_boiler_cite.boiler_audit_sqlite import (
    AuditStoreError,
    StaleSessionVersionError,
    VersionConflictError,
)
from grate_boiler_cite.coordinator import GrateBoilerCiteCoordinator
from grate_boiler_cite.furnace_stream_hub import (
    BackpressureQuotaError,
    SessionClosedError,
    SessionNotFoundError,
)

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, policy version, and buffer telemetry"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "GET", "path": "/api/v1/policy", "summary": "Inspect active SOP policy version and revocations"},
    {"method": "POST", "path": "/api/v1/policy/revoke", "summary": "Revoke an SOP revision with optimistic locking"},
    {"method": "POST", "path": "/api/v1/policy/rollback", "summary": "Rollback SOP catalog to a historical snapshot"},
    {"method": "POST", "path": "/api/v1/sessions", "summary": "Open a boiler unit streaming QA session"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/chunks", "summary": "Ingest UTF-8 or base64 stream chunk"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/commit", "summary": "Commit staged adjustments for session"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/abandon", "summary": "Drain a cut session and quarantine every unclosed frame"},
    {"method": "GET", "path": "/api/v1/advice", "summary": "List committed executable adjustment advice sheets"},
    {"method": "GET", "path": "/api/v1/quarantine", "summary": "List quarantined fragments and reason aggregates"},
]


def _make_handler(coordinator: GrateBoilerCiteCoordinator) -> type[BaseHTTPRequestHandler]:
    class BoilerCiteHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            try:
                if path == "/healthz":
                    self._send_json(HTTPStatus.OK, coordinator.health_summary())
                    return
                if path == "/routes":
                    self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTE_MANIFEST})
                    return
                if path == "/api/v1/policy":
                    ver_vals = query.get("version")
                    ver = int(ver_vals[0]) if ver_vals else None
                    snap = coordinator.get_policy_snapshot(ver)
                    self._send_json(HTTPStatus.OK, {"ok": True, "policy": snap.to_dict()})
                    return
                if path == "/api/v1/advice":
                    unit = query.get("unit", [None])[0]
                    limit = int(query.get("limit", ["100"])[0])
                    rows = coordinator.store.list_committed_advice(unit_id=unit, limit=limit)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "count": len(rows), "items": [r.to_dict() for r in rows]},
                    )
                    return
                if path == "/api/v1/quarantine":
                    sid = query.get("session_id", [None])[0]
                    limit = int(query.get("limit", ["200"])[0])
                    rows = coordinator.quarantine.list_entries(session_id=sid, limit=limit)
                    summary = coordinator.quarantine.summarize(session_id=sid)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "summary": summary.to_dict(),
                            "items": [r.to_dict() for r in rows],
                        },
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
            except (ValueError, AuditStoreError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                body = self._read_json_body()
                if path == "/api/v1/sessions":
                    unit_id = str(body.get("unit_id", "")).strip()
                    session_id = body.get("session_id")
                    desc = coordinator.open_session(
                        unit_id=unit_id,
                        session_id=None if session_id is None else str(session_id),
                    )
                    self._send_json(HTTPStatus.CREATED, {"ok": True, "session": desc.to_dict()})
                    return

                if path == "/api/v1/policy/revoke":
                    result = coordinator.revoke_sop(
                        expected_version=int(body["expected_version"]),
                        doc_id=str(body["doc_id"]).strip(),
                        revision=str(body["revision"]).strip(),
                        reason=str(body.get("reason", "revoked via api")),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, **result})
                    return

                if path == "/api/v1/policy/rollback":
                    result = coordinator.rollback_policy(
                        expected_version=int(body["expected_version"]),
                        target_version=int(body["target_version"]),
                        note=str(body.get("note", "")),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, **result})
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) == 5 and parts[:3] == ["api", "v1", "sessions"] and parts[4] == "chunks":
                    sid = parts[3]
                    if "chunk_b64" in body and body["chunk_b64"] is not None:
                        raw_bytes = base64.b64decode(str(body["chunk_b64"]))
                    elif "text" in body and body["text"] is not None:
                        raw_bytes = str(body["text"]).encode("utf-8")
                    else:
                        raw_bytes = b""
                    result = coordinator.feed_chunk(
                        sid,
                        raw_bytes,
                        finalize=bool(body.get("finalize", False)),
                        stage_adjustments=bool(body.get("stage_adjustments", False)),
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

                if len(parts) == 5 and parts[:3] == ["api", "v1", "sessions"] and parts[4] == "commit":
                    sid = parts[3]
                    result = coordinator.commit_staged(sid)
                    self._send_json(HTTPStatus.OK, result)
                    return

                if len(parts) == 5 and parts[:3] == ["api", "v1", "sessions"] and parts[4] == "abandon":
                    sid = parts[3]
                    reason = str(body.get("reason", "abandoned via api"))
                    result = coordinator.abandon_session(sid, reason=reason)
                    self._send_json(HTTPStatus.OK, result)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
            except VersionConflictError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "error_code": "VERSION_CONFLICT",
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                        "error": str(exc),
                    },
                )
            except StaleSessionVersionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "error_code": "STALE_POLICY_VERSION", "error": str(exc)},
                )
            except BackpressureQuotaError as exc:
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "error_code": "BUFFER_QUOTA_EXCEEDED", "error": str(exc)},
                )
            except SessionNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
            except SessionClosedError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
            except (KeyError, ValueError, TypeError, AuditStoreError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length == 0:
                return {}
            if length > 2 * 1024 * 1024:
                raise ValueError("request body exceeds 2 MiB limit")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return BoilerCiteHttpHandler


def create_http_server(
    coordinator: GrateBoilerCiteCoordinator,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> ThreadingHTTPServer:
    handler_cls = _make_handler(coordinator)
    return ThreadingHTTPServer((host, port), handler_cls)
