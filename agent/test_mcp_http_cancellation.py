from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class _SlowPlatformHandler(BaseHTTPRequestHandler):
    request_started = threading.Event()
    release_request = threading.Event()

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path.startswith("/api/cases/"):
            self.request_started.set()
            self.release_request.wait(timeout=15)
        payload = json.dumps({}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_listener(process: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=2)
            raise AssertionError(f"MCP server exited early.\n{stdout}\n{stderr}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("Timed out waiting for remote MCP server.")


class RemoteMCPHTTPCancellationTests(unittest.TestCase):
    def test_remote_owner_can_cancel_but_other_tenant_cannot(self) -> None:
        root = Path(__file__).resolve().parents[1]
        port = _free_port()
        mcp_url = f"http://127.0.0.1:{port}/mcp"
        token_a = "integration-cancel-token-a"
        token_b = "integration-cancel-token-b"

        _SlowPlatformHandler.request_started.clear()
        _SlowPlatformHandler.release_request.clear()
        platform_server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowPlatformHandler)
        platform_server.daemon_threads = True
        platform_thread = threading.Thread(target=platform_server.serve_forever, daemon=True)
        platform_thread.start()
        platform_url = f"http://127.0.0.1:{platform_server.server_port}"

        runtime_root = tempfile.TemporaryDirectory()
        env = {
            **os.environ,
            "AGENT_MCP_TRANSPORT": "streamable-http",
            "AGENT_MCP_HOST": "127.0.0.1",
            "AGENT_MCP_PORT": str(port),
            "AGENT_MCP_PUBLIC_URL": f"http://127.0.0.1:{port}",
            "AGENT_MCP_AUTH_TOKEN": "",
            "AGENT_MCP_CLIENT_TOKENS_JSON": json.dumps(
                {"platform-a": token_a, "platform-b": token_b}
            ),
            "AGENT_PLATFORM_TARGETS_JSON": json.dumps(
                {
                    "platform-a": {"base_url": platform_url},
                    "platform-b": {"base_url": platform_url},
                }
            ),
            "PLATFORM_HTTP_TIMEOUT_SECONDS": "30",
            "AGENT_RUNTIME_ROOT": runtime_root.name,
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "agent.mcp_server"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        async def call_tool(token: str, name: str, args: dict[str, object]) -> object:
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {token}"},
                timeout=httpx.Timeout(10, read=30),
            ) as client:
                async with streamable_http_client(mcp_url, http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        return await session.call_tool(name, args)

        try:
            _wait_for_listener(process, port)
            health = asyncio.run(call_tool(token_a, "get_agent_health", {}))
            health_payload = health.structuredContent or {}  # type: ignore[attr-defined]
            self.assertTrue(health_payload["capabilities"]["job_cancellation"])

            started = asyncio.run(
                call_tool(
                    token_a,
                    "start_platform_batch_auto",
                    {"cases": [{"platform_case_id": "case-owned"}]},
                )
            )
            started_payload = started.structuredContent or {}  # type: ignore[attr-defined]
            job_id = str(started_payload.get("job_id") or "")
            self.assertTrue(job_id)
            self.assertTrue(_SlowPlatformHandler.request_started.wait(timeout=5))

            rejected = asyncio.run(
                call_tool(token_b, "cancel_job", {"job_id": job_id, "reason": "cross tenant"})
            )
            self.assertTrue(rejected.isError)  # type: ignore[attr-defined]
            self.assertIn("cannot access this job", str(rejected.content))  # type: ignore[attr-defined]

            cancelled = asyncio.run(
                call_tool(token_a, "cancel_job", {"job_id": job_id, "reason": "Stopped over MCP."})
            )
            self.assertFalse(cancelled.isError)  # type: ignore[attr-defined]
            cancelled_payload = cancelled.structuredContent or {}  # type: ignore[attr-defined]
            self.assertEqual("failed", cancelled_payload.get("status"))
            self.assertTrue((cancelled_payload.get("result") or {}).get("cancelled"))
            self.assertEqual(
                "Stopped over MCP.",
                (cancelled_payload.get("result") or {}).get("cancellation_reason"),
            )
            _SlowPlatformHandler.release_request.set()
            time.sleep(0.5)

            status = asyncio.run(call_tool(token_a, "get_job_status", {"job_id": job_id}))
            status_payload = status.structuredContent or {}  # type: ignore[attr-defined]
            self.assertEqual("failed", status_payload.get("status"))
            self.assertTrue((status_payload.get("result") or {}).get("cancelled"))
        finally:
            _SlowPlatformHandler.release_request.set()
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
            platform_server.shutdown()
            platform_server.server_close()
            platform_thread.join(timeout=5)
            runtime_root.cleanup()


if __name__ == "__main__":
    unittest.main()
