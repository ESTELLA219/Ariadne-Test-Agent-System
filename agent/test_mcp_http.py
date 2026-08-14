from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class RemoteMCPHTTPTests(unittest.TestCase):
    def test_bearer_authenticated_streamable_http_lists_platform_tools(self) -> None:
        root = Path(__file__).resolve().parents[1]
        python = root / ".venv" / "Scripts" / "python.exe"
        port = _free_port()
        url = f"http://127.0.0.1:{port}/mcp"
        token = "integration-test-token"
        other_token = "integration-test-token-b"
        runtime_root = tempfile.TemporaryDirectory()
        env = {
            **os.environ,
            "AGENT_MCP_TRANSPORT": "streamable-http",
            "AGENT_MCP_HOST": "127.0.0.1",
            "AGENT_MCP_PORT": str(port),
            "AGENT_MCP_PUBLIC_URL": f"http://127.0.0.1:{port}",
            "AGENT_MCP_AUTH_TOKEN": "",
            "AGENT_MCP_CLIENT_TOKENS_JSON": f'{{"platform-a":"{token}","platform-b":"{other_token}"}}',
            "AGENT_RUNTIME_ROOT": runtime_root.name,
        }
        process = subprocess.Popen(
            [str(python), "-m", "agent.mcp_server"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    stdout, stderr = process.communicate(timeout=2)
                    self.fail(f"MCP server exited early.\n{stdout}\n{stderr}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("Timed out waiting for remote MCP server.")

            unauthorized = httpx.post(
                url,
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "unauthorized-test", "version": "1"},
                    },
                },
                timeout=5,
            )
            self.assertEqual(401, unauthorized.status_code)

            async def inspect() -> tuple[set[str], dict[str, object], object, object, object]:
                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=httpx.Timeout(10, read=30),
                ) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            tools = await session.list_tools()
                            health = await session.call_tool("get_agent_health", {})
                            cross_target = await session.call_tool(
                                "start_platform_batch_auto",
                                {
                                    "cases": [{"platform_case_id": "case-1"}],
                                    "platform_target_id": "platform-b",
                                },
                            )
                            local_state = await session.call_tool(
                                "get_route_asset_library",
                                {},
                            )
                            owned_job = await session.call_tool(
                                "start_platform_batch_auto",
                                {"cases": [{"platform_case_id": "case-owned"}]},
                            )
                owned_payload = owned_job.structuredContent or {}
                owned_job_id = str(owned_payload.get("job_id") or "")
                self.assertTrue(owned_job_id)
                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {other_token}"},
                    timeout=httpx.Timeout(10, read=30),
                ) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            cross_tenant_job = await session.call_tool(
                                "get_job_status",
                                {"job_id": owned_job_id},
                            )
                structured = health.structuredContent or {}
                return {tool.name for tool in tools.tools}, structured, cross_target, local_state, cross_tenant_job

            tool_names, health, cross_target, local_state, cross_tenant_job = asyncio.run(inspect())
            self.assertIn("start_platform_batch_auto", tool_names)
            self.assertIn("get_job_status", tool_names)
            self.assertIn("cancel_job", tool_names)
            self.assertTrue((health.get("capabilities") or {}).get("job_cancellation"))
            self.assertEqual("ok", health.get("status"))
            self.assertTrue(cross_target.isError)
            self.assertIn(
                "cannot access a different platform_target_id",
                str(cross_target.content),
            )
            self.assertTrue(local_state.isError)
            self.assertIn("unavailable to remote platform clients", str(local_state.content))
            self.assertTrue(cross_tenant_job.isError)
            self.assertIn("cannot access this job", str(cross_tenant_job.content))
        finally:
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
            runtime_root.cleanup()


if __name__ == "__main__":
    unittest.main()
