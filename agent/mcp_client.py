"""Helpers for stateful Playwright MCP client sessions."""

from __future__ import annotations

import os
import shutil
import json
import tempfile
from contextlib import asynccontextmanager
from contextlib import contextmanager
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from .browser_policy import effective_browser_headless
from .safety import filter_safe_tools, is_truthy


PLAYWRIGHT_SERVER_NAME = "playwright"
_SAFE_CHILD_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "NODE_PATH",
)


@dataclass
class PlaywrightMCPConnection:
    client: Any
    session: Any
    tools: list[Any]
    tool_names: list[str]
    command: str
    args: list[str]

    @property
    def connected(self) -> bool:
        return True


_PLAYWRIGHT_SECRET_KEYS = frozenset(
    {
        "TEST_USERNAME",
        "TEST_PASSWORD",
        "TEST_CAPTCHA",
        "TEST_PHONE",
        "TEST_SMS_CODE",
        "TEST_OTP",
        "TEST_MFA_CODE",
        "TEST_TOKEN",
        "TEST_AUTH_TOKEN",
    }
)


@contextmanager
def _temporary_playwright_secrets_file(secrets: Mapping[str, str] | None) -> Iterator[str]:
    """Expose task-scoped secrets to Playwright MCP without putting values in LLM messages."""

    cleaned = {
        key: str(value)
        for key, value in (secrets or {}).items()
        if key in _PLAYWRIGHT_SECRET_KEYS
        and str(value)
        and (len(str(value)) >= 4 or key not in {"TEST_CAPTCHA", "TEST_SMS_CODE", "TEST_OTP", "TEST_MFA_CODE"})
    }
    if not cleaned:
        yield ""
        return

    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".env",
        prefix="agent-playwright-secrets-",
        delete=False,
    )
    path = Path(handle.name)
    try:
        for key, value in sorted(cleaned.items()):
            handle.write(f"{key}={json.dumps(value, ensure_ascii=False)}\n")
        handle.close()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        yield str(path)
    finally:
        if not handle.closed:
            handle.close()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def build_playwright_mcp_config(
    *,
    headless: bool | None = None,
    secrets_path: str = "",
    storage_state: str = "",
    init_page: str = "",
    process_env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    args = ["@playwright/mcp@latest"]
    effective_headless = effective_browser_headless(headless)
    use_headless = is_truthy(os.getenv("HEADLESS")) if effective_headless is None else effective_headless
    if use_headless:
        args.append("--headless")
    if not is_truthy(os.getenv("PLAYWRIGHT_REUSE_PROFILE")):
        args.append("--isolated")
    if secrets_path:
        args.extend(["--secrets", secrets_path])
    if storage_state:
        args.extend(["--storage-state", storage_state])
    if init_page:
        args.extend(["--init-page", init_page])

    server: dict[str, Any] = {
        "transport": "stdio",
        "command": resolve_npx_command(),
        "args": args,
    }
    if process_env:
        server["env"] = {
            **{key: os.environ[key] for key in _SAFE_CHILD_ENV_KEYS if os.environ.get(key)},
            **{key: str(value) for key, value in process_env.items()},
        }
    return {PLAYWRIGHT_SERVER_NAME: server}


def resolve_npx_command() -> str:
    if os.name == "nt" and shutil.which("npx.cmd"):
        return "npx.cmd"
    if shutil.which("npx"):
        return "npx"
    if shutil.which("npx.cmd"):
        return "npx.cmd"
    raise RuntimeError("npx was not found. Install Node.js 20+ and make sure npm/npx are on PATH.")


@asynccontextmanager
async def playwright_mcp_session(
    *,
    headless: bool | None = None,
    secrets: Mapping[str, str] | None = None,
    storage_state: str = "",
    init_page: str = "",
    process_env: Mapping[str, str] | None = None,
) -> AsyncIterator[PlaywrightMCPConnection]:
    """Open one stateful MCP session for a single user request."""

    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools
    except ImportError as exc:
        raise RuntimeError(
            "Missing langchain-mcp-adapters. Run pip install -r requirements.txt first."
        ) from exc

    with _temporary_playwright_secrets_file(secrets) as secrets_path:
        config = build_playwright_mcp_config(
            headless=headless,
            secrets_path=secrets_path,
            storage_state=storage_state,
            init_page=init_page,
            process_env=process_env,
        )
        server_config = config[PLAYWRIGHT_SERVER_NAME]
        client = MultiServerMCPClient(config)

        if not hasattr(client, "session"):
            raise RuntimeError(
                "The current langchain-mcp-adapters version does not support client.session(...). "
                "Upgrade langchain-mcp-adapters so Playwright MCP can use a stateful session."
            )

        async with client.session(PLAYWRIGHT_SERVER_NAME) as session:
            tools = await load_mcp_tools(session)
            safe_tools = filter_safe_tools(tools)
            tool_names = [str(getattr(tool, "name", "")) for tool in safe_tools]

            if not tool_names:
                raise RuntimeError(
                    "Connected to Playwright MCP, but no safe tools are available. Check the MCP Server output."
                )

            yield PlaywrightMCPConnection(
                client=client,
                session=session,
                tools=safe_tools,
                tool_names=tool_names,
                command=str(server_config["command"]),
                args=list(server_config["args"]),
            )
