import asyncio
import contextlib
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bridge


MOCK_MCP = r"""
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mock", "version": "1"},
        }
    elif method == "tools/list":
        result = {
            "tools": [{
                "name": "echo",
                "description": "Echo a message",
                "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}},
            }]
        }
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": request["params"]["arguments"]["message"]}]}
    else:
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": "Method not found"},
        }), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


MOCK_SLOW_MCP = "import time\n" + MOCK_MCP.replace(
    '    elif method == "tools/call":\n',
    '    elif method == "tools/call":\n'
    '        time.sleep(float(request["params"]["arguments"].get("delay", 0)))\n',
)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._originless_patch = patch.object(bridge, "ALLOW_ORIGINLESS", True)
        self._originless_patch.start()

    def tearDown(self):
        self._originless_patch.stop()

    @contextlib.asynccontextmanager
    async def _ws_client(self, root, script):
        mock_path = root / "mock_mcp.py"
        mock_path.write_text(script, encoding="utf-8")
        config_path = root / "config.json"
        config_path.write_text(
            json.dumps(
                {"mcpServers": {"mock": {"command": sys.executable, "args": [str(mock_path)], "env": {}}}}
            ),
            encoding="utf-8",
        )
        manager = bridge.Bridge()
        with patch.object(bridge, "CONFIG_PATH", config_path):
            await manager.start_servers()
            try:
                async with bridge.websockets.serve(
                    manager.handle_client, "127.0.0.1", 0, max_size=None
                ) as server:
                    port = server.sockets[0].getsockname()[1]
                    async with bridge.websockets.connect(
                        f"ws://127.0.0.1:{port}", max_size=None
                    ) as client:
                        await client.recv()  # initial "connected" message
                        yield client
            finally:
                await manager.stop_servers()

    async def test_stdio_mcp_start_list_call_and_stop(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mock_path = Path(temp_dir) / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            server = bridge.MCPServer(
                "mock",
                {"command": sys.executable, "args": [str(mock_path)], "env": {}},
            )
            try:
                self.assertTrue(await server.start())
                self.assertTrue(server.alive)
                self.assertEqual([tool["name"] for tool in server.tools], ["echo"])
                result = await server.call_tool("echo", {"message": "hello"}, 2)
                self.assertEqual(result["content"][0]["text"], "hello")
            finally:
                await server.stop()
            self.assertFalse(server.alive)

    async def test_large_response_line_is_received(self):
        # Regression: a single JSON line larger than asyncio's default 64 KB
        # stream limit used to kill the stdout reader while the process stayed
        # alive, so every later request timed out.
        with tempfile.TemporaryDirectory() as temp_dir:
            mock_path = Path(temp_dir) / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            server = bridge.MCPServer(
                "mock",
                {"command": sys.executable, "args": [str(mock_path)], "env": {}},
            )
            try:
                self.assertTrue(await server.start())
                big_message = "x" * 200_000
                result = await server.call_tool("echo", {"message": big_message}, 10)
                self.assertEqual(result["content"][0]["text"], big_message)
                self.assertTrue(server.alive)
                follow_up = await server.call_tool("echo", {"message": "still works"}, 10)
                self.assertEqual(follow_up["content"][0]["text"], "still works")
            finally:
                await server.stop()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_websocket_extension_protocol(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mock_path = root / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "mock": {
                                "command": sys.executable,
                                "args": [str(mock_path)],
                                "env": {},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            manager = bridge.Bridge()
            with patch.object(bridge, "CONFIG_PATH", config_path):
                await manager.start_servers()
                try:
                    async with bridge.websockets.serve(
                        manager.handle_client, "127.0.0.1", 0
                    ) as server:
                        port = server.sockets[0].getsockname()[1]
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as client:
                            connected = json.loads(await client.recv())
                            self.assertEqual(connected["type"], "connected")
                            self.assertEqual(connected["servers"][0]["id"], "mock")

                            await client.send(json.dumps({"id": 1, "type": "list_tools"}))
                            tools = json.loads(await client.recv())
                            self.assertEqual(tools["type"], "tools")
                            self.assertEqual(tools["tools"][0]["server"], "mock")

                            await client.send(
                                json.dumps(
                                    {
                                        "id": 2,
                                        "type": "call_tool",
                                        "name": "echo",
                                        "arguments": {"message": "round trip"},
                                        "timeout": 2000,
                                    }
                                )
                            )
                            result = json.loads(await client.recv())
                            self.assertTrue(result["ok"])
                            self.assertEqual(result["text"], "round trip")
                finally:
                    await manager.stop_servers()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_repeated_identical_call_is_answered_from_previous_result(self):
        # Regression: when ChatGPT re-renders a turn it re-sends the very same tool
        # call, so `list_dir` ran again every ~30 s. A back-to-back identical call
        # must be answered from the result just produced, and a different call in
        # between must break the chain so real work still runs.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mock_path = root / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "mock": {
                                "command": sys.executable,
                                "args": [str(mock_path)],
                                "env": {},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            manager = bridge.Bridge()
            with patch.object(bridge, "CONFIG_PATH", config_path):
                await manager.start_servers()
                try:
                    mock_server = manager.servers["mock"]
                    calls = []
                    original_call_tool = mock_server.call_tool

                    async def counting_call_tool(tool_name, arguments, timeout):
                        calls.append((tool_name, dict(arguments)))
                        return await original_call_tool(tool_name, arguments, timeout)

                    mock_server.call_tool = counting_call_tool
                    async with bridge.websockets.serve(
                        manager.handle_client, "127.0.0.1", 0
                    ) as server:
                        port = server.sockets[0].getsockname()[1]
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as client:
                            await client.recv()  # initial "connected" message
                            payload = {
                                "type": "call_tool",
                                "name": "echo",
                                "arguments": {"message": "same call"},
                                "timeout": 2000,
                                "turn": "convA|1",
                            }

                            await client.send(json.dumps({"id": 1, **payload}))
                            first = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertTrue(first["ok"])
                            self.assertEqual(first["text"], "same call")
                            self.assertFalse(first.get("duplicate"))

                            await client.send(json.dumps({"id": 2, **payload}))
                            second = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertTrue(second["ok"])
                            self.assertEqual(second["text"], "same call")
                            self.assertTrue(second.get("duplicate"))
                            self.assertEqual(second["id"], 2)
                            # The real tool ran once; the repeat came from the cache.
                            self.assertEqual(len(calls), 1)

                            await client.send(
                                json.dumps(
                                    {
                                        "id": 3,
                                        **payload,
                                        "arguments": {"message": "different call"},
                                    }
                                )
                            )
                            third = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertEqual(third["text"], "different call")
                            self.assertFalse(third.get("duplicate"))
                            self.assertEqual(len(calls), 2)

                            # The chain was broken, so the old call runs again.
                            await client.send(json.dumps({"id": 4, **payload}))
                            fourth = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertEqual(fourth["text"], "same call")
                            self.assertFalse(fourth.get("duplicate"))
                            self.assertEqual(len(calls), 3)

                            # This one repeats the call just run, so it is answered
                            # from the cache, and the next one asks for real work.
                            await client.send(json.dumps({"id": 5, **payload}))
                            fifth = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertTrue(fifth.get("duplicate"))
                            self.assertEqual(len(calls), 3)

                            await client.send(json.dumps({"id": 6, **payload, "force": True}))
                            sixth = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertEqual(sixth["text"], "same call")
                            self.assertFalse(sixth.get("duplicate"))
                            self.assertEqual(len(calls), 4)

                        # A second client must not be answered from the first one's
                        # cached result: the replay guard is per connection.
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as other:
                            await other.recv()  # initial "connected" message
                            await other.send(json.dumps({"id": 7, **payload}))
                            seventh = json.loads(await asyncio.wait_for(other.recv(), 5))
                            self.assertEqual(seventh["text"], "same call")
                            self.assertFalse(seventh.get("duplicate"))
                            self.assertEqual(len(calls), 5)
                finally:
                    await manager.stop_servers()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_a_repeated_call_in_a_new_turn_runs_again(self):
        # Regression (review on d2c3bce): the replay cache keyed only on tool +
        # arguments, so an identical call in a LATER turn was answered with the
        # result from up to five minutes earlier. The turn is part of the key now:
        # the same call inside one turn is a retry, in a new turn it is new work.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mock_path = root / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps({"mcpServers": {"mock": {"command": sys.executable, "args": [str(mock_path)], "env": {}}}}),
                encoding="utf-8",
            )
            manager = bridge.Bridge()
            with patch.object(bridge, "CONFIG_PATH", config_path):
                await manager.start_servers()
                try:
                    mock_server = manager.servers["mock"]
                    calls = []
                    original_call_tool = mock_server.call_tool

                    async def counting_call_tool(tool_name, arguments, timeout):
                        calls.append((tool_name, dict(arguments)))
                        return await original_call_tool(tool_name, arguments, timeout)

                    mock_server.call_tool = counting_call_tool
                    async with bridge.websockets.serve(manager.handle_client, "127.0.0.1", 0) as server:
                        port = server.sockets[0].getsockname()[1]
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as client:
                            await client.recv()  # initial "connected" message
                            payload = {
                                "type": "call_tool",
                                "name": "echo",
                                "arguments": {"message": "same call"},
                                "timeout": 2000,
                                "turn": "convA|1",
                            }
                            await client.send(json.dumps({"id": 1, **payload}))
                            first = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertFalse(first.get("duplicate"))

                            # A retry inside the same turn is answered from the cache.
                            await client.send(json.dumps({"id": 2, **payload}))
                            second = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertTrue(second.get("duplicate"))
                            self.assertEqual(len(calls), 1)

                            # The next turn repeats the call on purpose: it must run.
                            await client.send(json.dumps({"id": 3, **payload, "turn": "convA|2"}))
                            third = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertEqual(third["text"], "same call")
                            self.assertFalse(third.get("duplicate"))
                            self.assertEqual(len(calls), 2)

                            # A client that states no turn cannot use the long cache,
                            # but an identical call right after itself is a re-render
                            # replay and must not become a second real execution.
                            no_turn = {k: v for k, v in payload.items() if k != "turn"}
                            await client.send(json.dumps({"id": 4, **no_turn}))
                            fourth = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertFalse(fourth.get("duplicate"))
                            await client.send(json.dumps({"id": 5, **no_turn}))
                            fifth = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertTrue(fifth.get("duplicate"))
                            self.assertEqual(len(calls), 3)
                finally:
                    await manager.stop_servers()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_a_turnless_repeat_after_the_replay_window_runs_again(self):
        # The turnless window is deliberately short: once it lapses, the same call
        # is new work again (the bridge must not hide a genuine second request).
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mock_path = root / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps({"mcpServers": {"mock": {"command": sys.executable, "args": [str(mock_path)], "env": {}}}}),
                encoding="utf-8",
            )
            manager = bridge.Bridge()
            with patch.object(bridge, "CONFIG_PATH", config_path), patch.object(
                bridge, "TURNLESS_REPLAY_TTL", 0.05
            ):
                await manager.start_servers()
                try:
                    mock_server = manager.servers["mock"]
                    calls = []
                    original_call_tool = mock_server.call_tool

                    async def counting_call_tool(tool_name, arguments, timeout):
                        calls.append((tool_name, dict(arguments)))
                        return await original_call_tool(tool_name, arguments, timeout)

                    mock_server.call_tool = counting_call_tool
                    async with bridge.websockets.serve(manager.handle_client, "127.0.0.1", 0) as server:
                        port = server.sockets[0].getsockname()[1]
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as client:
                            await client.recv()  # initial "connected" message
                            payload = {
                                "type": "call_tool",
                                "name": "echo",
                                "arguments": {"message": "no turn here"},
                                "timeout": 2000,
                            }
                            await client.send(json.dumps({"id": 1, **payload}))
                            first = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertFalse(first.get("duplicate"))

                            await asyncio.sleep(0.1)
                            await client.send(json.dumps({"id": 2, **payload}))
                            second = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertFalse(second.get("duplicate"))
                            self.assertEqual(len(calls), 2)
                finally:
                    await manager.stop_servers()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_a_disconnect_drops_the_cached_result(self):
        # Regression (review on d2c3bce): per-connection entries were never removed,
        # and CPython reuses object ids, so a later socket could inherit a stale
        # result. State must die with the connection.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mock_path = root / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps({"mcpServers": {"mock": {"command": sys.executable, "args": [str(mock_path)], "env": {}}}}),
                encoding="utf-8",
            )
            manager = bridge.Bridge()
            with patch.object(bridge, "CONFIG_PATH", config_path):
                await manager.start_servers()
                try:
                    mock_server = manager.servers["mock"]
                    calls = []
                    original_call_tool = mock_server.call_tool

                    async def counting_call_tool(tool_name, arguments, timeout):
                        calls.append((tool_name, dict(arguments)))
                        return await original_call_tool(tool_name, arguments, timeout)

                    mock_server.call_tool = counting_call_tool
                    async with bridge.websockets.serve(manager.handle_client, "127.0.0.1", 0) as server:
                        port = server.sockets[0].getsockname()[1]
                        payload = {
                            "type": "call_tool",
                            "name": "echo",
                            "arguments": {"message": "same call"},
                            "timeout": 2000,
                            "turn": "convA|1",
                        }
                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as client:
                            await client.recv()
                            await client.send(json.dumps({"id": 1, **payload}))
                            first = json.loads(await asyncio.wait_for(client.recv(), 5))
                            self.assertFalse(first.get("duplicate"))
                        # The socket is closed: nothing may be left to answer from.
                        await asyncio.sleep(0.2)
                        self.assertEqual(manager._last_calls, {})
                        self.assertEqual(manager._client_tokens, {})

                        async with bridge.websockets.connect(f"ws://127.0.0.1:{port}") as other:
                            await other.recv()
                            await other.send(json.dumps({"id": 2, **payload}))
                            second = json.loads(await asyncio.wait_for(other.recv(), 5))
                            self.assertEqual(second["text"], "same call")
                            self.assertFalse(second.get("duplicate"))
                            self.assertEqual(len(calls), 2)
                finally:
                    await manager.stop_servers()

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_slow_tool_call_does_not_block_ping(self):
        # Regression: requests used to be handled inline in the socket read loop,
        # so one slow tool call stopped the bridge from reading pings/pongs.
        with tempfile.TemporaryDirectory() as temp_dir:
            async with self._ws_client(Path(temp_dir), MOCK_SLOW_MCP) as client:
                await client.send(
                    json.dumps(
                        {
                            "id": 1,
                            "type": "call_tool",
                            "name": "echo",
                            "arguments": {"message": "slow", "delay": 1.5},
                            "timeout": 10000,
                        }
                    )
                )
                await client.send(json.dumps({"id": 2, "type": "ping"}))
                first = json.loads(await asyncio.wait_for(client.recv(), 1.0))
                self.assertEqual(first["type"], "pong")
                second = json.loads(await asyncio.wait_for(client.recv(), 8))
                self.assertTrue(second["ok"])
                self.assertEqual(second["text"], "slow")

    @unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
    async def test_large_tool_result_over_websocket(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            async with self._ws_client(Path(temp_dir), MOCK_MCP) as client:
                big_message = "y" * 400_000
                await client.send(
                    json.dumps(
                        {
                            "id": 1,
                            "type": "call_tool",
                            "name": "echo",
                            "arguments": {"message": big_message},
                            "timeout": 20000,
                        }
                    )
                )
                result = json.loads(await asyncio.wait_for(client.recv(), 20))
                self.assertTrue(result["ok"])
                self.assertEqual(result["text"], big_message)

    async def test_oversized_mcp_line_does_not_kill_server(self):
        # Regression: a response line over the stream limit used to kill the
        # stdout reader, mark the server dead and trigger a restart.
        original = asyncio.create_subprocess_exec

        async def small_limit(*args, **kwargs):
            kwargs["limit"] = 64 * 1024
            return await original(*args, **kwargs)

        with tempfile.TemporaryDirectory() as temp_dir:
            mock_path = Path(temp_dir) / "mock_mcp.py"
            mock_path.write_text(MOCK_MCP, encoding="utf-8")
            server = bridge.MCPServer(
                "mock",
                {"command": sys.executable, "args": [str(mock_path)], "env": {}},
            )
            try:
                with patch.object(bridge.asyncio, "create_subprocess_exec", small_limit):
                    self.assertTrue(await server.start())
                with self.assertRaises(RuntimeError) as ctx:
                    await server.call_tool("echo", {"message": "x" * 400_000}, 10)
                self.assertIn("too large", str(ctx.exception))
                self.assertTrue(server.alive)
                follow_up = await server.call_tool("echo", {"message": "still works"}, 10)
                self.assertEqual(follow_up["content"][0]["text"], "still works")
            finally:
                await server.stop()

    def test_bridge_version_matches_the_extension_manifest(self):
        # The popup prints both numbers side by side, so a drifting bridge version
        # makes the display meaningless. One number, two files.
        manifest_path = Path(__file__).parent / "snapgent-extension" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(bridge.BRIDGE_VERSION, manifest["version"])

    def test_duplicate_tool_names_are_server_qualified(self):
        first = bridge.MCPServer("vscode", {})
        second = bridge.MCPServer("extra", {})
        first.process = SimpleNamespace(returncode=None)
        second.process = SimpleNamespace(returncode=None)
        first.ready = second.ready = True
        first.tools = [{"name": "get_state"}]
        second.tools = [{"name": "get_state"}]

        manager = bridge.Bridge()
        manager.servers = {"vscode": first, "extra": second}
        manager._rebuild_catalog()

        self.assertEqual(
            [tool["name"] for tool in manager._catalog],
            ["vscode/get_state", "extra/get_state"],
        )
        self.assertIs(manager._resolve_tool("extra/get_state")[0], second)
        self.assertIsNone(manager._resolve_tool("get_state")[0])

    async def test_refresh_tools_picks_up_tools_published_after_startup(self):
        # Regression: when start.bat launches before VS Code has a workspace open,
        # tools/list returns [] at startup. Once a folder is opened later,
        # refresh_tools() must pick up the advertised tools on the live server.
        mock_late = (
            "import json, sys\n"
            "list_calls = 0\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if 'id' not in req:\n"
            "        continue\n"
            "    m = req.get('method')\n"
            "    if m == 'initialize':\n"
            "        res = {'protocolVersion': req['params']['protocolVersion'], 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'mock', 'version': '1'}}\n"
            "    elif m == 'tools/list':\n"
            "        list_calls += 1\n"
            "        res = {'tools': [] if list_calls == 1 else [{'name': 'list_dir', 'description': 'List dir', 'inputSchema': {'type': 'object', 'properties': {}}}]}\n"
            "    else:\n"
            "        res = {}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            mock_path = Path(temp_dir) / "mock_late.py"
            mock_path.write_text(mock_late, encoding="utf-8")
            server = bridge.MCPServer(
                "vscode",
                {"command": sys.executable, "args": [str(mock_path)], "env": {}},
            )
            try:
                self.assertTrue(await server.start())
                self.assertEqual(server.tools, [])
                self.assertTrue(await server.refresh_tools(timeout=5))
                self.assertEqual([t["name"] for t in server.tools], ["list_dir"])
                self.assertFalse(await server.refresh_tools(timeout=5))
            finally:
                await server.stop()


@unittest.skipIf(bridge.websockets is None, "websockets package is not installed")
class OriginGuardTests(unittest.IsolatedAsyncioTestCase):
    @contextlib.asynccontextmanager
    async def _server(self, with_gate: bool = True):
        manager = bridge.Bridge()
        if with_gate:
            server = await bridge._serve_bridge(manager, 0)
            try:
                ipv4_socket = next(sock for sock in server.sockets if sock.family == socket.AF_INET)
                yield ipv4_socket.getsockname()[1]
            finally:
                server.close()
                await server.wait_closed()
            return
        async with bridge.websockets.serve(manager.handle_client, "127.0.0.1", 0) as server:
            yield server.sockets[0].getsockname()[1]

    def test_origin_allowlist(self):
        extension_id = "a" * 32
        allowed = [f"chrome-extension://{extension_id}", f"CHROME-EXTENSION://{extension_id.upper()}"]
        rejected = [
            None,
            "",
            f"chrome-extension://{'b' * 32}",
            "https://evil.example",
            "http://127.0.0.1:17614",
            "http://localhost:3000",
            "moz-extension://0f0f0f0f-1111-2222-3333-444444444444",
            "safari-web-extension://A1B2C3D4",
            "null",
            "file://",
            "app://obsidian.md",
            "chrome-extension://",
            "chrome-extension:/missing-slashes",
        ]
        with patch.object(bridge, "EXTENSION_ID", extension_id), patch.object(
            bridge, "EXTENSION_ORIGIN", f"chrome-extension://{extension_id}"
        ), patch.object(bridge, "ALLOW_ORIGINLESS", False):
            for origin in allowed:
                self.assertTrue(bridge._origin_allowed(origin), origin)
            for origin in rejected:
                self.assertFalse(bridge._origin_allowed(origin), origin)

    async def test_serve_bridge_rejects_a_page_origin_at_the_handshake(self):
        async with self._server() as port:
            with self.assertRaises(Exception) as caught:
                async with bridge.websockets.connect(
                    f"ws://127.0.0.1:{port}", origin="https://evil.example"
                ):
                    pass
        status = getattr(getattr(caught.exception, "response", None), "status_code", None)
        self.assertEqual(status, 403, f"{type(caught.exception).__name__}: {caught.exception}")

    async def test_serve_bridge_accepts_an_extension_origin(self):
        extension_id = "a" * 32
        with patch.object(bridge, "EXTENSION_ID", extension_id), patch.object(
            bridge, "EXTENSION_ORIGIN", f"chrome-extension://{extension_id}"
        ):
            async with self._server() as port:
                async with bridge.websockets.connect(
                    f"ws://127.0.0.1:{port}", origin=f"chrome-extension://{extension_id}"
                ) as client:
                    connected = json.loads(await client.recv())
        self.assertEqual(connected["type"], "connected")

    async def test_serve_bridge_rejects_a_client_without_an_origin(self):
        async with self._server() as port:
            with self.assertRaises(Exception) as caught:
                async with bridge.websockets.connect(f"ws://127.0.0.1:{port}"):
                    pass
        status = getattr(getattr(caught.exception, "response", None), "status_code", None)
        self.assertEqual(status, 403, f"{type(caught.exception).__name__}: {caught.exception}")

    async def test_legacy_gate_returns_a_tuple_rejection(self):
        # websockets <= 13 calls process_request(path, headers) and expects a response
        # tuple; keep that path working for users who pin an older websockets.
        class LegacyServe:
            __module__ = "websockets.legacy.server"

        with patch.object(bridge.websockets, "serve", LegacyServe), patch.object(bridge, "log"):
            gate = bridge._build_origin_gate()
            extension_id = "a" * 32
            with patch.object(bridge, "EXTENSION_ID", extension_id), patch.object(
                bridge, "EXTENSION_ORIGIN", f"chrome-extension://{extension_id}"
            ), patch.object(bridge, "ALLOW_ORIGINLESS", False):
                self.assertIsNone(await gate("/", {"Origin": f"chrome-extension://{extension_id}"}))
                self.assertEqual(await gate("/", {}), (403, [], b"Origin not allowed.\n"))
            response = await gate("/", {"Origin": "https://evil.example"})
        self.assertEqual(response, (403, [], b"Origin not allowed.\n"))

    async def test_handler_still_closes_a_page_origin_without_the_gate(self):
        # Defence in depth: a server started without process_request (an older bridge or
        # a third-party wrapper) must not process a single frame from a page origin.
        async with self._server(with_gate=False) as port:
            async with bridge.websockets.connect(
                f"ws://127.0.0.1:{port}", origin="https://evil.example"
            ) as client:
                with self.assertRaises(Exception) as caught:
                    await asyncio.wait_for(client.recv(), 5)
        close_code = getattr(getattr(caught.exception, "rcvd", None), "code", None)
        if close_code is None:
            close_code = getattr(caught.exception, "code", None)
        self.assertEqual(
            close_code,
            1008,
            f"{type(caught.exception).__name__}: {caught.exception}",
        )


if __name__ == "__main__":
    unittest.main()
