"""A stand-in for the Capsulate API that runs on this machine, for tests without a key or a network.

It answers the real ``capsulate`` SDK through an httpx transport: a launch makes a "capsule" that is this machine,
exec runs the argv as a local subprocess (stdin, cwd and the timeout included, as the API does), and the files API
reads and writes local paths (parent folders made, errors worded as the API words them, and the limits production
has: no empty upload, a bare 502 above about 5 MiB written or 2 MiB read in one call). Every request
is recorded, and a test can make the next matching request fail. Kept the same in every Capsulate integration package.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx
from capsulate import Capsulate

KEY = "cap_live_fake_key_for_tests"
BASE = "https://api.capsulate.test"
FILE_MAX = 32 << 20
#: Production's real limits for one files call, below the 32 MiB of the contract (checked 2026-12-20: 5.5 MiB
#: written and 2 MiB read pass, 6 MiB written and 2.5 MiB read answer a bare 502).
WRITE_CALL_MAX = 5 << 20
READ_CALL_MAX = 2 << 20


class FakeApi:
    def __init__(self) -> None:
        self.capsules: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self.failures: list[tuple[str, str, int, Any]] = []
        self.drops: list[tuple[str, str, int, Any]] = []
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.limits: dict[str, Any] = {
            "teamId": "team-1",
            "tier": "free",
            "capsuleTypes": ["linux"],
            "lifetimeMinutes": 60,
            "maxPersistent": 0,
            "maxConcurrent": 1,
        }
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    # ---- test controls ----

    def fail_next(self, method: str, path_suffix: str, status: int, body: Any = None) -> None:
        """The next request whose method matches and whose path ends with ``path_suffix`` answers ``status``."""
        self.failures.append((method, path_suffix, status, body if body is not None else {"error": "injected"}))

    def drop_next_answer(self, method: str, path_suffix: str, status: int = 502, body: Any = None) -> None:
        """The next request whose method matches and whose path ends with ``path_suffix`` is done (an exec runs to its
        end), but its answer is lost on the way back: the caller gets ``status``, as when a gateway drops a response."""
        self.drops.append((method, path_suffix, status, body if body is not None else "Bad Gateway"))

    def expire(self, session_id: str) -> None:
        """End a capsule at its time limit, as the API does at minute 60 on Free: its calls answer 409."""
        self.capsules[session_id]["status"] = "EXPIRED"

    def routes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _ in self.calls]

    def execs(self) -> list[list[str]]:
        return [b["cmd"] for m, p, b in self.calls if m == "POST" and p.endswith("/exec")]

    def client(self) -> Capsulate:
        return Capsulate(KEY, base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(self)))

    # ---- the transport ----

    def __call__(self, request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = None
        path = request.url.path.removeprefix("/api/v1")
        with self._lock:
            self.calls.append((request.method, path, body))
            for i, (m, suffix, status, fbody) in enumerate(self.failures):
                if m == request.method and path.endswith(suffix):
                    del self.failures[i]
                    return httpx.Response(status, text=fbody) if isinstance(fbody, str) else httpx.Response(status, json=fbody)
        try:
            status, payload = self._route(request.method, path, dict(request.url.params), body)
        except _Fail as f:
            status, payload = f.status, f.text
        with self._lock:
            for i, (m, suffix, dstatus, dbody) in enumerate(self.drops):
                if m == request.method and path.endswith(suffix):
                    del self.drops[i]
                    return httpx.Response(dstatus, text=dbody) if isinstance(dbody, str) else httpx.Response(dstatus, json=dbody)
        return httpx.Response(status, text=payload) if isinstance(payload, str) else httpx.Response(status, json=payload)

    def _route(self, method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, Any]:
        parts = path.strip("/").split("/")
        if parts == ["limits"] and method == "GET":
            return 200, self.limits
        if parts == ["sessions"] and method == "POST":
            if not body.get("skill"):  # as the API: templateId and size are required unless a skill gives them
                for field, name in (("templateId", "TemplateID"), ("size", "Size")):
                    if not body.get(field):
                        said = f"Key: 'CreateSessionRequest.{name}' Error:Field validation for '{name}' failed on the 'required' tag"
                        return 400, {"error": "validation_failed", "message": said}
            snap = body.get("snapshotId")
            if snap and snap not in self.snapshots:
                return 404, {"error": "not_found", "message": f"snapshot not found: {snap}"}
            sid = f"sess-fake-{next(self._ids)}"
            cap = {
                "sessionId": sid,
                "status": "ACTIVE",
                "templateId": body.get("templateId"),
                "size": body.get("size"),
                "teamId": "team-1",
                "launch": body,
            }
            self.capsules[sid] = cap
            return 200, {k: v for k, v in cap.items() if k != "launch"}
        if len(parts) < 2 or parts[0] != "sessions":
            raise _Fail(404, "404 page not found")
        cap = self.capsules.get(parts[1])
        if cap is not None and len(parts) == 4 and parts[2] == "snapshots" and method == "DELETE":
            # As the API: a snapshot is deleted by the capsule it came from, also after that capsule is gone.
            if self.snapshots.get(parts[3], {}).get("sessionId") != parts[1]:
                return 404, {"error": "not_found", "message": f"snapshot {parts[3]} not found"}
            del self.snapshots[parts[3]]
            return 200, {"deleted": parts[3]}
        if cap is None or cap["status"] == "DESTROYED":
            return 404, {"error": "not_found", "message": f"session {parts[1]} not found"}
        rest = parts[2:]
        if not rest and method == "GET":
            return 200, {k: v for k, v in cap.items() if k != "launch"}
        if cap["status"] == "EXPIRED" and rest:
            raise _Fail(409, "This capsule reached its time limit and is being removed.")
        if not rest and method == "DELETE":
            cap["status"] = "DESTROYED"
            return 200, {"sessionId": cap["sessionId"], "status": "DESTROYING"}
        if rest == ["suspend"] and method == "POST":
            cap["status"] = "SUSPENDED"
            return 200, {"status": "SUSPENDED"}
        if rest == ["resume"] and method == "POST":
            cap["status"] = "ACTIVE"
            return 200, {"status": "ACTIVE"}
        if cap["status"] != "ACTIVE":
            return 409, {"error": "not_active", "message": f"session is {cap['status']}"}
        if rest == ["exec"] and method == "POST":
            return 200, _exec(body)
        if rest == ["snapshot"] and method == "POST":
            snap_id = f"snap-fake-{next(self._ids)}"
            self.snapshots[snap_id] = {"id": snap_id, "sessionId": cap["sessionId"], "name": (body or {}).get("name") or ""}
            return 200, self.snapshots[snap_id]
        if rest == ["files"] and method == "POST":
            return 200, _write(body)
        if rest == ["files"] and method == "GET":
            return 200, _read(query)
        raise _Fail(404, "404 page not found")


class _Fail(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status, self.text = status, text


def _exec(body: dict[str, Any]) -> dict[str, Any]:
    timeout = int(body.get("timeoutSec") or 30)
    if timeout > 600:
        raise _Fail(400, "timeoutSec must be at most 600")
    stdin = body.get("stdin")
    try:
        proc = subprocess.Popen(
            body["cmd"],
            cwd=body.get("cwd") or None,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        raise _Fail(502, f"Exec failed: {e}") from e
    try:
        out, err = proc.communicate(stdin.encode() if stdin is not None else None, timeout=timeout)
    except subprocess.TimeoutExpired:
        # As the API: answer at the timeout and leave the command running.
        return {"stdout": "", "stderr": "", "exitCode": -1, "timedOut": True, "durationMs": timeout * 1000}
    return {
        "stdout": out.decode("utf-8", "replace"),
        "stderr": err.decode("utf-8", "replace"),
        "exitCode": proc.returncode,
        "durationMs": 1,
    }


def _write(body: dict[str, Any]) -> dict[str, Any]:
    if not body.get("contentB64"):
        raise _Fail(400, "contentB64 is required")
    raw = base64.b64decode(body["contentB64"])
    if len(raw) > WRITE_CALL_MAX:
        raise _Fail(502, "Bad Gateway")
    p = Path(body["path"])
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        os.chmod(p, int(body.get("mode") or "0644", 8))
    except OSError as e:
        raise _Fail(502, f"File upload failed: capsule_file_write failed (exit 1): sh: 1: cannot create {p}: {e.strerror}") from e
    return {"path": str(p), "bytesWritten": len(raw)}


def _read(query: dict[str, str]) -> dict[str, Any]:
    p = Path(query["path"])
    cap = int(query.get("maxBytes") or FILE_MAX)
    cap = FILE_MAX if cap <= 0 or cap > FILE_MAX else cap
    try:
        if p.is_dir():
            raise IsADirectoryError(21, "Is a directory")
        size = p.stat().st_size
        with p.open("rb") as f:
            data = f.read(cap)
    except OSError as e:
        raise _Fail(502, f'File download failed: cannot read "{p}": sh: 1: cannot open {p}: {e.strerror}') from e
    if len(data) > READ_CALL_MAX:
        raise _Fail(502, "Bad Gateway")
    return {"path": str(p), "contentB64": base64.b64encode(data).decode(), "size": len(data), "truncated": size > cap}
