"""Local IPC: one JSON request and one JSON response per Unix-socket connection.

Request:  {"op": "<name>", "args": {...}}\n
Response: {"ok": true, "result": ...}\n   or   {"ok": false, "error": {"code": "...", "message": "..."}}\n

The socket lives on a shared Docker volume with mode 0660, so only processes
running as the shared uid/gid (supervisor and gateway) can connect. No TCP.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

MAX_MESSAGE = 1 << 20


class IPCError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


Handler = Callable[[Dict[str, Any]], Awaitable[Any]]


async def serve_unix(path: Path, handlers: Dict[str, Handler], mode: int = 0o660) -> asyncio.AbstractServer:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.unlink()
    except FileNotFoundError:
        pass

    async def on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not line or len(line) > MAX_MESSAGE:
                raise IPCError("bad_request", "empty or oversized request")
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                raise IPCError("bad_request", "invalid JSON") from exc
            op = req.get("op") if isinstance(req, dict) else None
            args = req.get("args") or {}
            if op not in handlers or not isinstance(args, dict):
                raise IPCError("unknown_op", f"unknown operation {op!r}")
            result = await handlers[op](args)
            resp = {"ok": True, "result": result}
        except IPCError as exc:
            resp = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        except asyncio.TimeoutError:
            resp = {"ok": False, "error": {"code": "timeout", "message": "request timed out"}}
        except Exception as exc:  # noqa: BLE001 - report, never crash the server
            resp = {"ok": False, "error": {"code": "internal", "message": type(exc).__name__}}
        try:
            writer.write(json.dumps(resp, default=str).encode() + b"\n")
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_unix_server(on_conn, path=str(path), limit=MAX_MESSAGE)
    os.chmod(path, mode)
    return server


async def call(path: Path, op: str, args: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Any:
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path), limit=MAX_MESSAGE), timeout=5)
    except (FileNotFoundError, ConnectionRefusedError, asyncio.TimeoutError) as exc:
        raise IPCError("unavailable", "supervisor is not reachable") from exc
    try:
        writer.write(json.dumps({"op": op, "args": args or {}}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise IPCError("timeout", f"{op} timed out") from exc
    finally:
        writer.close()
    if not line:
        raise IPCError("unavailable", "empty response")
    resp = json.loads(line)
    if not resp.get("ok"):
        err = resp.get("error") or {}
        raise IPCError(err.get("code", "error"), err.get("message", "unknown error"))
    return resp.get("result")


def call_sync(path: Path, op: str, args: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Any:
    return asyncio.run(call(path, op, args, timeout))
