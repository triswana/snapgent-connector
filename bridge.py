#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Modified from herdodp/snapgent-connector for Windows + Chrome + Gemini + VS Code MCP.
"""Local WebSocket bridge connecting Gemini (Chrome) to VS Code MCP on Windows."""

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import websockets
except ImportError:
    websockets = None


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
LOG_PATH = ROOT / "logs" / "bridge_debug.log"
HOSTS = ["127.0.0.1", "::1"]
PORT = int(os.environ.get("ZS_BRIDGE_PORT", "17613"))

# WebSocket origin policy. Production connections must come from the configured
# Chrome extension ID; origin-less clients are disabled unless explicitly enabled.
EXTENSION_ID = os.environ.get("ZS_EXTENSION_ID", "").strip().lower()
EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")
EXTENSION_ORIGIN = (
    f"chrome-extension://{EXTENSION_ID}"
    if EXTENSION_ID_RE.fullmatch(EXTENSION_ID)
    else ""
)
ALLOW_ORIGINLESS = os.environ.get("ZS_ALLOW_ORIGINLESS", "").strip() == "1"
EXTRA_ORIGINS = tuple(
    origin.strip().lower()
    for origin in os.environ.get("ZS_BRIDGE_EXTRA_ORIGINS", "").split(",")
    if origin.strip()
)


def _origin_allowed(origin: Optional[str]) -> bool:
    candidate = (origin or "").strip().lower()
    if not candidate:
        return ALLOW_ORIGINLESS
    if candidate in EXTRA_ORIGINS:
        return True
    return bool(EXTENSION_ORIGIN) and candidate == EXTENSION_ORIGIN


def _websocket_origin(websocket: Any) -> Optional[str]:
    request = getattr(websocket, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    try:
        return headers.get("Origin")
    except Exception:
        return None


def _build_origin_gate() -> Optional[Any]:
    """Reject foreign origins during the handshake, across websockets API versions.

    websockets >= 14 serves with ``process_request(connection, request)`` and expects a
    Response from ``connection.respond()``; older releases call ``process_request(path,
    request_headers)`` and expect a ``(status, headers, body)`` tuple.
    """
    if websockets is None:
        return None
    serve = getattr(websockets, "serve", None)
    modern = str(getattr(serve, "__module__", "")).startswith("websockets.asyncio")

    if modern:
        async def process_request(connection: Any, request: Any) -> Any:
            origin = request.headers.get("Origin")
            if _origin_allowed(origin):
                return None
            log(f"rejected websocket origin={origin!r}")
            return connection.respond(403, "Origin not allowed.\n")
        return process_request

    async def process_request_legacy(path: Any, request_headers: Any) -> Any:
        origin = request_headers.get("Origin")
        if _origin_allowed(origin):
            return None
        log(f"rejected websocket origin={origin!r}")
        return (403, [], b"Origin not allowed.\n")
    return process_request_legacy


MCP_PROTOCOL_VERSION = "2024-11-05"
BRIDGE_VERSION = "3.9.17"
MAX_LOG_CHARS = 1000
MAX_CONCURRENT_REQUESTS = 32
BIG_PAYLOAD_THREAD_BYTES = 256 * 1024
# Transport-level replay guard. Two live extension instances can share this bridge
# (the daily Chrome and the CDP test Chrome both load the same unpacked folder), and
# a stale instance keeps re-sending one identical call - measured: the same
# `list_dir` every 30-40 s for over an hour because that process still runs the old
# bundle in memory. Re-running it cannot yield new information, so an identical call
# that arrives AGAIN right after itself is answered from the previous result.
# Deliberately narrow: only a consecutive repeat (list_dir -> write_file -> list_dir
# is never suppressed) and only within this window.
DUPLICATE_CALL_TTL = 300.0

# A caller that sends no turn id cannot be answered from the long cache: a repeat
# may be deliberate new work, and only the caller knows. But a byte-identical call
# that arrives seconds apart is a re-render replay, not a new request: the page
# re-dispatches the same DOM chip, and an extension that predates the turn threading
# (or the workspace probe, which never carries a turn) re-sends the identical call
# over and over. Running that again multiplies turns in a long chat and is one of
# the ways such a chat hits provider rate limits, so a turnless repeat is answered
# from the previous result - but only inside this short window. After it, the call
# is real work again, which keeps an intentional repeat honest.
TURNLESS_REPLAY_TTL = 5.0

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=str(LOG_PATH),
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def log(message: str) -> None:
    logging.info(message)
    print(message, flush=True)


def _json_line(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class MCPServer:
    def __init__(self, server_id: str, config: Dict[str, Any]) -> None:
        self.server_id = server_id
        self.config = config
        self.process: Optional[asyncio.subprocess.Process] = None
        self.tools: List[Dict[str, Any]] = []
        self._next_id = 1
        self._pending: Dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._start_lock = asyncio.Lock()
        self.error: Optional[str] = None
        self.ready = False

    @property
    def alive(self) -> bool:
        reader_dead = bool(self._reader_task and self._reader_task.done())
        return bool(self.process and self.process.returncode is None and not reader_dead)

    async def start(self) -> bool:
        async with self._start_lock:
            if self.alive and self.ready:
                return True
            await self.stop()
            command = self.config.get("command")
            args = self.config.get("args", [])
            if not isinstance(command, str) or not command.strip():
                self.error = "MCP server command is missing."
                log(f"[{self.server_id}] {self.error}")
                return False
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                self.error = "MCP server args must be an array of strings."
                log(f"[{self.server_id}] {self.error}")
                return False

            env = os.environ.copy()
            server_env = self.config.get("env", {})
            if not isinstance(server_env, dict):
                self.error = "MCP server env must be an object."
                log(f"[{self.server_id}] {self.error}")
                return False
            env.update({str(key): str(value) for key, value in server_env.items()})
            try:
                self.process = await asyncio.create_subprocess_exec(
                    command,
                    *args,
                    cwd=str(ROOT),
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=128 * 1024 * 1024,
                )
            except (OSError, ValueError) as error:
                self.error = str(error)
                log(f"[{self.server_id}] failed to launch: {self.error}")
                return False

            self.tools = []
            self.error = None
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._read_stderr())
            try:
                await self._request(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "snapgent-bridge", "version": BRIDGE_VERSION},
                    },
                    timeout=12,
                )
                await self._notify("notifications/initialized")
                await self.refresh_tools(timeout=20)
                self.ready = True
                log(f"[{self.server_id}] MCP server up ({len(self.tools)} tools advertised)")
                return True
            except (asyncio.TimeoutError, RuntimeError, OSError, ValueError) as error:
                self.error = str(error)
                log(f"[{self.server_id}] MCP startup failed: {self.error}")
                await self.stop()
                return False

    async def refresh_tools(self, timeout: float = 10) -> bool:
        """Re-query tools/list when the server is alive (e.g. VS Code folder opened later)."""
        if not self.alive:
            return False
        result = await self._request("tools/list", {}, timeout=timeout)
        raw_tools = result.get("tools", []) if isinstance(result, dict) else []
        if not isinstance(raw_tools, list):
            raise RuntimeError("MCP tools/list returned an invalid tool list.")
        next_tools = [
            tool for tool in raw_tools
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        ]
        changed = next_tools != self.tools
        self.tools = next_tools
        return changed

    async def stop(self) -> None:
        process = self.process
        self.process = None
        self.tools = []
        self.ready = False
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        tasks = [task for task in (self._reader_task, self._stderr_task) if task]
        self._reader_task = None
        self._stderr_task = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError(f"{self.server_id} MCP server stopped."))
        self._pending.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not process or process.returncode is not None:
            return
        if process.stdin:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def _send(self, payload: Dict[str, Any]) -> None:
        process = self.process
        if not process or process.returncode is not None or not process.stdin:
            raise RuntimeError(f"{self.server_id} MCP server is offline.")
        data = (_json_line(payload) + "\n").encode("utf-8")
        async with self._write_lock:
            process.stdin.write(data)
            await process.stdin.drain()

    async def _request(
        self, method: str, params: Dict[str, Any], timeout: float = 30
    ) -> Any:
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
            response = await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            detail = response["error"]
            if isinstance(detail, dict):
                raise RuntimeError(str(detail.get("message") or detail))
            raise RuntimeError(str(detail))
        return response.get("result")

    async def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params or {},
            }
        )

    async def call_tool(
        self, tool_name: str, arguments: Dict[str, Any], timeout: float
    ) -> Dict[str, Any]:
        if not self.alive:
            raise RuntimeError(self.error or f"{self.server_id} MCP server is offline.")
        result = await self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout=timeout,
        )
        return result if isinstance(result, dict) else {"content": [{"text": str(result)}]}

    async def _read_stdout(self) -> None:
        process = self.process
        if not process or not process.stdout:
            return
        try:
            while True:
                try:
                    line = await process.stdout.readline()
                except ValueError:
                    # Response line exceeded the stream limit. Discard the rest of it,
                    # fail waiting requests with a clear error, and keep the server alive.
                    log(f"[{self.server_id}] MCP response exceeded the buffer limit; discarding it.")
                    while True:
                        chunk = await process.stdout.read(1024 * 1024)
                        if not chunk or b"\n" in chunk:
                            break
                    for future in list(self._pending.values()):
                        if not future.done():
                            future.set_exception(
                                RuntimeError(
                                    f"{self.server_id} MCP response was too large (over 128 MB). "
                                    "Request a smaller range or fewer items."
                                )
                            )
                    continue
                if not line:
                    break
                try:
                    if len(line) > BIG_PAYLOAD_THREAD_BYTES:
                        message = await asyncio.to_thread(lambda raw=line: json.loads(raw.decode("utf-8")))
                    else:
                        message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    log(f"[{self.server_id}] ignored non-JSON MCP stdout.")
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self._pending.get(request_id)
                    if future and not future.done():
                        future.set_result(message)
        except asyncio.CancelledError:
            raise
        except (ValueError, asyncio.LimitOverrunError) as error:
            log(f"[{self.server_id}] MCP stdout read failed: {error}")
        finally:
            if self.process is process and process.returncode is None:
                log(f"[{self.server_id}] MCP stdout closed.")
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(RuntimeError(f"{self.server_id} MCP server disconnected."))

    async def _read_stderr(self) -> None:
        process = self.process
        if not process or not process.stderr:
            return
        try:
            while True:
                line = await process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    log(f"[{self.server_id}] stderr: {text[:MAX_LOG_CHARS]}")
        except asyncio.CancelledError:
            raise


class Bridge:
    def __init__(self) -> None:
        self.servers: Dict[str, MCPServer] = {}
        self.clients = set()
        self._client_lock = asyncio.Lock()
        self._catalog: List[Dict[str, Any]] = []
        # Replay guard state, keyed by a monotonic per-connection token instead of
        # id(websocket): the interpreter reuses an object id after a disconnect, and
        # an entry keyed by it would answer a later, unrelated connection.
        self._last_calls: Dict[int, Dict[str, Any]] = {}
        self._client_tokens: Dict[int, int] = {}
        self._next_client_token = 0

    def load_config(self) -> Dict[str, Dict[str, Any]]:
        if not CONFIG_PATH.exists():
            return {}
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read {CONFIG_PATH.name}: {error}") from error
        servers = config.get("mcpServers") if isinstance(config, dict) else None
        if not isinstance(servers, dict):
            raise RuntimeError(f"{CONFIG_PATH.name} must contain an object named mcpServers.")
        return {
            server_id: value
            for server_id, value in servers.items()
            if isinstance(server_id, str)
            and isinstance(value, dict)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", server_id)
        }

    async def start_servers(self) -> None:
        config = self.load_config()
        self.servers = {
            server_id: MCPServer(server_id, server_config)
            for server_id, server_config in config.items()
        }
        async def _start_one(server: MCPServer) -> None:
            try:
                await server.start()
            except Exception as error:
                server.error = str(error)
                log(f"[{server.server_id}] unexpected startup error: {error}")
            # Publish each server as soon as it is ready so slow ones do not block the rest.
            self._rebuild_catalog()
            await self.broadcast(self._connected_message())

        await asyncio.gather(*(_start_one(server) for server in self.servers.values()))
        self._rebuild_catalog()
        self._log_health()

    async def stop_servers(self) -> None:
        await asyncio.gather(*(server.stop() for server in self.servers.values()))
        self.servers.clear()
        self._catalog = []

    def _rebuild_catalog(self) -> None:
        entries = []
        for server in self.servers.values():
            if server.alive:
                entries.extend((server.server_id, tool) for tool in server.tools)
        name_counts: Dict[str, int] = {}
        for _, tool in entries:
            name_counts[tool["name"]] = name_counts.get(tool["name"], 0) + 1
        self._catalog = []
        for server_id, tool in entries:
            bare_name = tool["name"]
            name = f"{server_id}/{bare_name}" if name_counts[bare_name] > 1 else bare_name
            self._catalog.append(
                {
                    "name": name,
                    "server": server_id,
                    "description": tool.get("description", ""),
                    "inputSchema": tool.get("inputSchema", {"type": "object", "properties": {}}),
                }
            )

    def _server_status(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": server.server_id,
                "alive": server.alive,
                "tools": len(server.tools) if server.alive else 0,
            }
            for server in self.servers.values()
        ]

    def _log_health(self) -> None:
        ids = ", ".join(self.servers) or "none"
        active = ", ".join(server.server_id for server in self.servers.values() if server.alive) or "none"
        log(f"configured {len(self.servers)} MCP server(s): {ids}  (active: {active})")
        total = len(self._catalog)
        log(f"ready {total} tools available ({len(self.servers)} MCP server(s))")

    def _connected_message(self) -> Dict[str, Any]:
        return {
            "type": "connected",
            "bridge_version": BRIDGE_VERSION,
            "mcp_alive": any(server.alive for server in self.servers.values()),
            "tools": self._catalog,
            "servers": self._server_status(),
        }

    async def broadcast(self, message: Dict[str, Any]) -> None:
        async with self._client_lock:
            clients = list(self.clients)
        if not clients:
            return
        await asyncio.gather(
            *(self._send_client(client, message) for client in clients),
            return_exceptions=True,
        )

    async def _send_client(self, client: Any, message: Dict[str, Any]) -> None:
        try:
            text = message.get("text") if isinstance(message, dict) else None
            heavy = bool(
                isinstance(message, dict)
                and (
                    (isinstance(text, str) and len(text) > BIG_PAYLOAD_THREAD_BYTES)
                    or message.get("images")
                )
            )
            payload = await asyncio.to_thread(_json_line, message) if heavy else _json_line(message)
            await client.send(payload)
        except Exception as error:
            log(f"send to client failed: {type(error).__name__}: {str(error)[:200]}")

    async def handle_client(self, websocket: Any, _path: Optional[str] = None) -> None:
        origin = _websocket_origin(websocket)
        if not _origin_allowed(origin):
            # Defence in depth: even if a server was started without the handshake gate,
            # a page origin never reaches the request loop that can run tools.
            log(f"rejected websocket origin={origin!r} peer={getattr(websocket, 'remote_address', None)}")
            try:
                await websocket.close(code=1008, reason="Origin not allowed")
            except Exception:
                pass
            return
        async with self._client_lock:
            self.clients.add(websocket)
        try:
            _hdr = {}
            _req = getattr(websocket, "request", None)
            if _req is not None and getattr(_req, "headers", None) is not None:
                _hdr = {k: _req.headers.get(k) for k in ("Origin", "User-Agent", "Sec-WebSocket-Protocol")}
            _peer = getattr(websocket, "remote_address", None)
        except Exception:
            _hdr, _peer = {}, None
        log(f"extension connected path={_path!r} peer={_peer} nclients={len(self.clients)} hdr={_hdr}")
        await self._send_client(websocket, self._connected_message())
        pending: set = set()
        limiter = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def _run(request: Dict[str, Any]) -> None:
            async with limiter:
                try:
                    await self._handle_request(websocket, request)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    log(f"request handler error: {error}")
                    await self._send_client(
                        websocket,
                        {
                            "type": "tool_result",
                            "id": request.get("id"),
                            "ok": False,
                            "kind": "tool_error",
                            "error": f"Bridge error: {error}",
                        },
                    )

        try:
            async for raw in websocket:
                try:
                    if len(raw) > BIG_PAYLOAD_THREAD_BYTES:
                        request = await asyncio.to_thread(json.loads, raw)
                    else:
                        request = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    await self._send_client(websocket, {"type": "error", "error": "Invalid JSON request."})
                    continue
                if not isinstance(request, dict):
                    await self._send_client(websocket, {"type": "error", "error": "Request must be a JSON object."})
                    continue
                task = asyncio.create_task(_run(request))
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            for task in list(pending):
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            async with self._client_lock:
                self.clients.discard(websocket)
            self._forget_client(websocket)
            log("extension disconnected")

    def _client_token(self, websocket: Any) -> int:
        """Stable id for one live connection, used to key the replay cache.

        `id(websocket)` alone is not safe across connections: CPython reuses an
        object id once the socket is gone, so an entry left behind by a previous
        connection could answer a new one. A monotonic token, discarded in
        `_forget_client`, cannot outlive its socket.
        """
        key = id(websocket)
        token = self._client_tokens.get(key)
        if token is None:
            self._next_client_token += 1
            token = self._next_client_token
            self._client_tokens[key] = token
        return token

    def _forget_client(self, websocket: Any) -> None:
        """Drop every piece of per-connection state when the socket closes."""
        key = id(websocket)
        token = self._client_tokens.pop(key, None)
        if token is not None:
            self._last_calls.pop(token, None)

    async def _handle_request(self, websocket: Any, request: Dict[str, Any]) -> None:
        request_id = request.get("id")
        kind = request.get("type")
        if kind == "call_tool":
            try:
                peer = getattr(websocket, "remote_address", None)
            except Exception:
                peer = None
            log(f"[call] conn={id(websocket) % 100000} peer={peer} keys={sorted(request.keys())}")
        if kind == "ping":
            await self._send_client(websocket, {"type": "pong", "id": request_id})
        elif kind == "list_tools":
            changed = False
            for server in list(self.servers.values()):
                if server.alive and not server.tools:
                    try:
                        if await server.refresh_tools(timeout=10):
                            changed = True
                    except (asyncio.TimeoutError, RuntimeError, OSError, ValueError):
                        pass
            if changed:
                self._rebuild_catalog()
            await self._send_client(
                websocket,
                {
                    **self._connected_message(),
                    "type": "tools",
                    "id": request_id,
                },
            )
        elif kind == "call_tool":
            await self._call_tool(websocket, request)
        elif kind == "restart_mcp":
            try:
                await self.stop_servers()
                await self.start_servers()
                response = {
                    "type": "mcp_status",
                    "id": request_id,
                    "ok": True,
                    "alive": any(server.alive for server in self.servers.values()),
                    "tools": self._catalog,
                    "servers": self._server_status(),
                }
            except (OSError, RuntimeError) as error:
                response = {"type": "mcp_status", "id": request_id, "ok": False, "alive": False, "error": str(error)}
            await self._send_client(websocket, response)
            await self.broadcast(self._connected_message())
        else:
            await self._send_client(
                websocket,
                {"type": "error", "id": request_id, "error": f"Unknown bridge request: {kind}"},
            )

    async def _call_tool(self, websocket: Any, request: Dict[str, Any]) -> None:
        request_id = request.get("id")
        name = request.get("name")
        arguments = request.get("arguments") or {}
        timeout = request.get("timeout", 120000)
        if not isinstance(name, str) or not isinstance(arguments, dict):
            await self._send_client(
                websocket,
                {"type": "tool_result", "id": request_id, "ok": False, "error": "Invalid tool call."},
            )
            return
        try:
            timeout_seconds = max(1.0, min(float(timeout) / 1000, 300.0))
        except (TypeError, ValueError):
            timeout_seconds = 120.0
        # Replay guard (see DUPLICATE_CALL_TTL): a re-rendered turn re-sends the
        # call it already ran, so the bridge answers that exact call from the result
        # it just produced instead of running it again.
        #
        # Deduplication is scoped to ONE logical call. The extension states which
        # turn the call belongs to ("turn": "<conversation>|<turn>"), so an identical
        # call in a later turn carries a different turn id and really runs - a
        # legitimate repeat is never answered from a stale result. A caller that
        # sends no turn id is honoured only inside TURNLESS_REPLAY_TTL: a byte-identical
        # call seconds apart is a re-render replay, while the same call later is real
        # work. A caller that really wants the work redone sends "force": true, and
        # two sockets are never answered from each other's results.
        turn = request.get("turn")
        if isinstance(turn, str):
            turn = turn.strip() or None
        else:
            turn = None
        try:
            if turn:
                sig = json.dumps({"n": name, "a": arguments, "t": turn}, sort_keys=True, ensure_ascii=False)
                replay_ttl = DUPLICATE_CALL_TTL
            else:
                # Turnless: identity is the bare call, honoured only for a few
                # seconds (see TURNLESS_REPLAY_TTL) so a re-render replay is not
                # turned into a second real execution.
                sig = json.dumps({"n": name, "a": arguments}, sort_keys=True, ensure_ascii=False)
                replay_ttl = TURNLESS_REPLAY_TTL
        except (TypeError, ValueError):
            sig = None
            replay_ttl = DUPLICATE_CALL_TTL
        client_key = self._client_token(websocket)
        now = time.time()
        for stale_key in [k for k, v in self._last_calls.items() if now - v.get("at", 0) > DUPLICATE_CALL_TTL]:
            self._last_calls.pop(stale_key, None)
        last = self._last_calls.get(client_key)
        if (
            request.get("force") is not True
            and sig
            and last
            and last.get("sig") == sig
            and now - last.get("at", 0) <= replay_ttl
        ):
            cached = dict(last.get("response") or {})
            if cached:
                cached["id"] = request_id
                cached["duplicate"] = True
                await self._send_client(websocket, cached)
                log(f"<- {name} (repeated identical call - answered from the previous result)")
                return
        # Any different call breaks the chain, so an ordinary repeat after real work
        # still runs for real.
        self._last_calls.pop(client_key, None)
        server, tool_name = self._resolve_tool(name)
        # Isolation: the extension states which server is selected. The bridge refuses to
        # run a tool that belongs to any other server (requests without the field keep
        # the old behaviour).
        allowed = request.get("server")
        if isinstance(allowed, str) and allowed:
            if server is None and "/" not in name:
                allowed_server = self.servers.get(allowed)
                if allowed_server and allowed_server.alive and any(t["name"] == name for t in allowed_server.tools):
                    server, tool_name = allowed_server, name
            if server is not None and server.server_id != allowed:
                await self._send_client(
                    websocket,
                    {
                        "type": "tool_result",
                        "id": request_id,
                        "ok": False,
                        "kind": "unknown_tool",
                        "error": f"MCP tool not available for the selected server: {name}",
                    },
                )
                return
        if not server:
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": "unknown_tool",
                    "error": f"Unknown or unavailable MCP tool: {name}",
                },
            )
            return
        try:
            result = await server.call_tool(tool_name, arguments, timeout_seconds)
            text_parts = []
            images = []
            for item in result.get("content", []):
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    text_parts.append(item["text"])
                elif item.get("type") == "image" and isinstance(item.get("data"), str):
                    images.append(
                        {
                            "data": item["data"],
                            "mimeType": item.get("mimeType", "image/png"),
                        }
                    )
            structured = result.get("structuredContent")
            if not text_parts and structured is not None:
                text_parts.append(json.dumps(structured, ensure_ascii=False))
            text = "\n".join(text_parts)
            if result.get("isError"):
                await self._send_client(
                    websocket,
                    {"type": "tool_result", "id": request_id, "ok": False, "error": text or "MCP tool failed."},
                )
            else:
                response = {"type": "tool_result", "id": request_id, "ok": True, "text": text, "images": images}
                await self._send_client(websocket, response)
                if sig:
                    self._last_calls[client_key] = {
                        "sig": sig,
                        "at": time.time(),
                        "response": {"type": "tool_result", "ok": True, "text": text, "images": images},
                    }
            log(f"<- {name} ({text[:120].replace(chr(10), ' ')})")
        except (asyncio.TimeoutError, RuntimeError, OSError, ValueError) as error:
            message = str(error)
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": "timeout" if isinstance(error, asyncio.TimeoutError) else "tool_error",
                    "error": message,
                },
            )
            log(f"<- {name} ERROR: {message[:MAX_LOG_CHARS]}")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": "tool_error",
                    "error": f"Bridge error: {message}",
                },
            )
            log(f"<- {name} UNEXPECTED: {message[:MAX_LOG_CHARS]}")

    def _resolve_tool(self, name: str) -> Tuple[Optional[MCPServer], str]:
        if "/" in name:
            server_id, bare_name = name.split("/", 1)
            server = self.servers.get(server_id)
            if server and server.alive and any(tool["name"] == bare_name for tool in server.tools):
                return server, bare_name
        matches = [
            (server, tool)
            for server in self.servers.values()
            if server.alive
            for tool in server.tools
            if tool["name"] == name
        ]
        if len(matches) == 1:
            return matches[0][0], name
        return None, name


async def _serve_bridge(bridge_instance: "Bridge", port: int = PORT) -> Any:
    """Start the extension WebSocket server with the origin gate already attached."""
    gate = _build_origin_gate()
    options = dict(
        process_request=gate,
        max_size=128 * 1024 * 1024,
        max_queue=256,
        ping_interval=20,
        ping_timeout=90,
    )
    try:
        return await websockets.serve(bridge_instance.handle_client, HOSTS, port, **options)
    except Exception:
        return await websockets.serve(bridge_instance.handle_client, "127.0.0.1", port, **options)


async def run() -> None:
    if websockets is None:
        raise RuntimeError(
            "The 'websockets' package is required. Install it with "
            f"'{sys.executable} -m pip install websockets'."
        )
    if not EXTENSION_ORIGIN:
        raise RuntimeError(
            "Set ZS_EXTENSION_ID to the 32-character ID shown for this extension "
            "at chrome://extensions before starting the bridge."
        )
    bridge = Bridge()
    server = await _serve_bridge(bridge)
    listening_msg = f"listening on ws://127.0.0.1:{PORT}"
    try:
        opened = {sock.getsockname()[0] for sock in (server.sockets or [])}
        if "::1" in opened or "::" in opened:
            listening_msg = f"listening on ws://127.0.0.1:{PORT} and ws://[::1]:{PORT}"
    except Exception:
        pass
    log(f"snapgent bridge v{BRIDGE_VERSION}")
    log(f"{listening_msg} - load the extension and open Gemini in Chrome")
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    async def _startup_then_monitor() -> None:
        # Servers start in parallel after the websocket is already listening;
        # the monitor only begins once the initial startup has finished.
        try:
            await bridge.start_servers()
        except RuntimeError as error:
            log(f"config error: {error}")
        await _monitor_servers(bridge)

    monitor_task = asyncio.create_task(_startup_then_monitor())
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop_event.wait()
    finally:
        monitor_task.cancel()
        await asyncio.gather(monitor_task, return_exceptions=True)
        server.close()
        await server.wait_closed()
        await bridge.stop_servers()
        log("bridge stopped")


async def _monitor_servers(bridge: Bridge) -> None:
    failures: Dict[str, int] = {}
    next_try: Dict[str, float] = {}

    def _state() -> Tuple[Tuple[str, bool, int], ...]:
        return tuple(sorted((s.server_id, s.alive, len(s.tools)) for s in bridge.servers.values()))

    last_state = _state()
    while True:
        await asyncio.sleep(5)
        for server in list(bridge.servers.values()):
            sid = server.server_id
            if server.alive:
                failures.pop(sid, None)
                next_try.pop(sid, None)
                if not server.tools:
                    try:
                        await server.refresh_tools(timeout=5)
                    except (asyncio.TimeoutError, RuntimeError, OSError, ValueError):
                        pass
                continue
            if time.monotonic() < next_try.get(sid, 0.0):
                continue
            count = failures.get(sid, 0)
            if count < 3 or count % 20 == 0:
                log(f"[{sid}] MCP server disconnected; restarting (attempt {count + 1}).")
            try:
                ok = await server.start()
            except Exception as error:
                server.error = str(error)
                log(f"[{sid}] unexpected restart error: {error}")
                ok = False
            if ok:
                failures.pop(sid, None)
                next_try.pop(sid, None)
            else:
                failures[sid] = count + 1
                delay = min(300.0, 5.0 * (2 ** min(count, 6)))
                next_try[sid] = time.monotonic() + delay
        state = _state()
        if state != last_state:
            last_state = state
            bridge._rebuild_catalog()
            bridge._log_health()
            await bridge.broadcast(bridge._connected_message())


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (OSError, RuntimeError, ValueError) as error:
        log(f"FATAL: {error}")
        raise SystemExit(1)
