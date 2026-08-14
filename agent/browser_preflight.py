"""Deterministic browser setup shared by Planner and Executor."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any

from .safety import redact_sensitive_text, safe_json_dumps


DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 720
DEFAULT_SETTLE_SECONDS = 2
MAX_SNAPSHOT_CHARS = 12000


@dataclass
class BrowserPreflightResult:
    steps: list[str] = field(default_factory=list)
    snapshot_text: str = ""


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return default

    try:
        value = int(raw_value)
    except ValueError:
        return default

    return max(minimum, min(maximum, value))


def _env_key(value: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in value).strip("_").upper()


def _first_env_int(names: tuple[str, ...], default: int, *, minimum: int, maximum: int) -> int:
    for name in names:
        raw_value = os.getenv(name, "").strip()
        if not raw_value:
            continue
        try:
            value = int(raw_value)
        except ValueError:
            continue
        return max(minimum, min(maximum, value))
    return default


def preflight_viewport() -> tuple[int, int]:
    return (
        _env_int("BROWSER_VIEWPORT_WIDTH", DEFAULT_VIEWPORT_WIDTH, minimum=320, maximum=3840),
        _env_int("BROWSER_VIEWPORT_HEIGHT", DEFAULT_VIEWPORT_HEIGHT, minimum=320, maximum=2160),
    )


def preflight_settle_seconds() -> int:
    return _env_int("BROWSER_PREFLIGHT_SETTLE_SECONDS", DEFAULT_SETTLE_SECONDS, minimum=0, maximum=15)


def _tool_by_name(mcp: Any, name: str) -> Any | None:
    for tool in getattr(mcp, "tools", []) or []:
        if str(getattr(tool, "name", "")) == name:
            return tool
    return None


def _preflight_tool_timeout_seconds(stage_name: str, tool_name: str) -> int:
    stage_key = _env_key(stage_name)
    tool_key = _env_key(tool_name)
    if stage_key.startswith("CASE_SPLIT"):
        default = 120 if tool_name == "browser_navigate" else 60
    else:
        default = 45 if tool_name in {"browser_navigate", "browser_snapshot"} else 20
    return _first_env_int(
        (
            f"{stage_key}_PREFLIGHT_{tool_key}_TIMEOUT_SECONDS",
            f"{stage_key}_PREFLIGHT_TOOL_TIMEOUT_SECONDS",
            f"BROWSER_PREFLIGHT_{tool_key}_TIMEOUT_SECONDS",
            "BROWSER_PREFLIGHT_TOOL_TIMEOUT_SECONDS",
        ),
        default,
        minimum=1,
        maximum=180,
    )


def _tool_name(tool: Any) -> str:
    return str(getattr(tool, "name", "") or tool.__class__.__name__ or "unknown_tool")


async def _invoke_tool(tool: Any, args: dict[str, Any], *, stage_name: str) -> Any:
    name = _tool_name(tool)
    timeout_seconds = _preflight_tool_timeout_seconds(stage_name, name)
    try:
        if hasattr(tool, "ainvoke"):
            return await asyncio.wait_for(tool.ainvoke(args), timeout=timeout_seconds)
        return await asyncio.wait_for(asyncio.to_thread(tool.invoke, args), timeout=timeout_seconds)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        args_preview = safe_json_dumps(args, max_length=400)
        message = (
            f"{stage_name} preflight tool {name} timed out after {timeout_seconds}s "
            f"with args {args_preview}. This happened before LLM Explorer could run; "
            f"increase {_env_key(stage_name)}_PREFLIGHT_TOOL_TIMEOUT_SECONDS or check page load/MCP health."
        )
        raise TimeoutError(redact_sensitive_text(message)) from exc
    except Exception as exc:
        message = f"{stage_name} preflight tool {name} failed: {type(exc).__name__}: {exc}"
        raise RuntimeError(redact_sensitive_text(message)) from exc


def _snapshot_preview(snapshot: Any) -> str:
    if isinstance(snapshot, str):
        text = snapshot
    elif isinstance(snapshot, list):
        text_blocks = [
            str(item.get("text") or "")
            for item in snapshot
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        text = "\n".join(block for block in text_blocks if block) or safe_json_dumps(
            snapshot,
            max_length=MAX_SNAPSHOT_CHARS,
        )
    else:
        text = safe_json_dumps(snapshot, max_length=MAX_SNAPSHOT_CHARS)
    if len(text) >= MAX_SNAPSHOT_CHARS:
        return text[: MAX_SNAPSHOT_CHARS - 3] + "..."
    return text


async def run_browser_preflight(
    *,
    mcp: Any,
    initial_url: str | None,
    stage_name: str,
    capture_snapshot: bool = True,
    settle_seconds: int | None = None,
) -> BrowserPreflightResult:
    """Run a stable browser preflight before handing control to the LLM."""

    steps: list[str] = []
    width, height = preflight_viewport()
    settle_seconds = preflight_settle_seconds() if settle_seconds is None else max(0, min(15, settle_seconds))

    resize_tool = _tool_by_name(mcp, "browser_resize")
    if resize_tool is not None:
        await _invoke_tool(resize_tool, {"width": width, "height": height}, stage_name=stage_name)
        steps.append(f"{stage_name} preflight resized browser to {width}x{height}.")

    if initial_url:
        navigate_tool = _tool_by_name(mcp, "browser_navigate")
        if navigate_tool is not None:
            await _invoke_tool(navigate_tool, {"url": initial_url}, stage_name=stage_name)
            steps.append(f"{stage_name} preflight navigated to the initial URL.")

    if settle_seconds > 0:
        wait_tool = _tool_by_name(mcp, "browser_wait_for")
        if wait_tool is not None:
            await _invoke_tool(wait_tool, {"time": settle_seconds}, stage_name=stage_name)
            steps.append(f"{stage_name} preflight waited {settle_seconds} seconds for page stability.")

    snapshot_text = ""
    snapshot_tool = _tool_by_name(mcp, "browser_snapshot")
    if capture_snapshot and snapshot_tool is not None:
        snapshot = await _invoke_tool(snapshot_tool, {}, stage_name=stage_name)
        snapshot_text = _snapshot_preview(snapshot)
        steps.append(f"{stage_name} preflight captured the initial accessibility snapshot.")

    return BrowserPreflightResult(steps=steps, snapshot_text=snapshot_text)
