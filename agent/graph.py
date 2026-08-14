"""LangGraph powered Web testing agent."""

from __future__ import annotations

import asyncio
import hashlib
import operator
import os
import re
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from openai import APIConnectionError, APIStatusError, AuthenticationError, BadRequestError, RateLimitError
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from .context_budget import compact_text, context_hard_tokens, context_target_tokens, estimate_text_tokens
from .mcp_client import playwright_mcp_session
from .paths import PROJECT_ROOT, RUNTIME_ROOT
from .prompts import SYSTEM_PROMPT
from .safety import (
    redact_sensitive_text,
    safe_json_dumps,
    validate_initial_url,
    validate_user_request,
)


RUNS_DIR = RUNTIME_ROOT / "runs"


@dataclass(frozen=True)
class LLMProviderSpec:
    id: str
    label: str
    kind: Literal["openai", "gemini", "openai_compatible", "openai_http"]
    api_key_envs: tuple[str, ...]
    model_env: str
    default_model: str
    base_url_env: str | None = None
    default_base_url: str | None = None


LLM_PROVIDER_SPECS: dict[str, LLMProviderSpec] = {
    "openai": LLMProviderSpec(
        id="openai",
        label="OpenAI",
        kind="openai",
        api_key_envs=("OPENAI_API_KEY",),
        model_env="OPENAI_MODEL",
        default_model="gpt-5.5",
        base_url_env="OPENAI_BASE_URL",
    ),
    "openai_http": LLMProviderSpec(
        id="openai_http",
        label="OpenAI-compatible HTTP",
        kind="openai_http",
        api_key_envs=("OPENAI_HTTP_API_KEY", "OPENAI_API_KEY"),
        model_env="OPENAI_HTTP_MODEL",
        default_model="gpt-5.5",
        base_url_env="OPENAI_HTTP_BASE_URL",
    ),
    "gemini": LLMProviderSpec(
        id="gemini",
        label="Google Gemini",
        kind="gemini",
        api_key_envs=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        model_env="GEMINI_MODEL",
        default_model="gemini-2.5-flash",
    ),
    "qwen": LLMProviderSpec(
        id="qwen",
        label="Alibaba Qwen / DashScope",
        kind="openai_compatible",
        api_key_envs=("DASHSCOPE_API_KEY", "ALIBABA_API_KEY"),
        model_env="QWEN_MODEL",
        default_model="qwen-plus",
        base_url_env="QWEN_BASE_URL",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    "doubao": LLMProviderSpec(
        id="doubao",
        label="ByteDance Doubao / Ark",
        kind="openai_compatible",
        api_key_envs=("ARK_API_KEY", "VOLCENGINE_API_KEY", "DOUBAO_API_KEY"),
        model_env="DOUBAO_MODEL",
        default_model="doubao-seed-1-6-250615",
        base_url_env="DOUBAO_BASE_URL",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
    ),
    "deepseek": LLMProviderSpec(
        id="deepseek",
        label="DeepSeek",
        kind="openai_compatible",
        api_key_envs=("DEEPSEEK_API_KEY",),
        model_env="DEEPSEEK_MODEL",
        default_model="deepseek-v4-flash",
        base_url_env="DEEPSEEK_BASE_URL",
        default_base_url="https://api.deepseek.com",
    ),
    "kimi": LLMProviderSpec(
        id="kimi",
        label="Moonshot Kimi",
        kind="openai_compatible",
        api_key_envs=("MOONSHOT_API_KEY", "KIMI_API_KEY"),
        model_env="KIMI_MODEL",
        default_model="moonshot-v1-8k",
        base_url_env="KIMI_BASE_URL",
        default_base_url="https://api.moonshot.cn/v1",
    ),
    "zhipu": LLMProviderSpec(
        id="zhipu",
        label="Zhipu GLM",
        kind="openai_compatible",
        api_key_envs=("ZHIPUAI_API_KEY", "BIGMODEL_API_KEY"),
        model_env="ZHIPU_MODEL",
        default_model="glm-4-flash",
        base_url_env="ZHIPU_BASE_URL",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
    ),
    "baidu": LLMProviderSpec(
        id="baidu",
        label="Baidu Qianfan / ERNIE",
        kind="openai_compatible",
        api_key_envs=("QIANFAN_API_KEY", "BAIDU_API_KEY"),
        model_env="BAIDU_MODEL",
        default_model="ernie-4.5-turbo-128k",
        base_url_env="BAIDU_BASE_URL",
        default_base_url="https://qianfan.baidubce.com/v2",
    ),
    "tencent": LLMProviderSpec(
        id="tencent",
        label="Tencent Hunyuan",
        kind="openai_compatible",
        api_key_envs=("HUNYUAN_API_KEY", "TENCENT_HUNYUAN_API_KEY"),
        model_env="TENCENT_MODEL",
        default_model="hunyuan-turbo",
        base_url_env="TENCENT_BASE_URL",
        default_base_url="https://api.hunyuan.cloud.tencent.com/v1",
    ),
    "minimax": LLMProviderSpec(
        id="minimax",
        label="MiniMax",
        kind="openai_compatible",
        api_key_envs=("MINIMAX_API_KEY",),
        model_env="MINIMAX_MODEL",
        default_model="MiniMax-M1",
        base_url_env="MINIMAX_BASE_URL",
        default_base_url="https://api.minimax.chat/v1",
    ),
    "baichuan": LLMProviderSpec(
        id="baichuan",
        label="Baichuan",
        kind="openai_compatible",
        api_key_envs=("BAICHUAN_API_KEY",),
        model_env="BAICHUAN_MODEL",
        default_model="Baichuan4-Turbo",
        base_url_env="BAICHUAN_BASE_URL",
        default_base_url="https://api.baichuan-ai.com/v1",
    ),
    "custom": LLMProviderSpec(
        id="custom",
        label="Custom OpenAI-compatible",
        kind="openai_compatible",
        api_key_envs=("CUSTOM_OPENAI_API_KEY",),
        model_env="CUSTOM_OPENAI_MODEL",
        default_model="",
        base_url_env="CUSTOM_OPENAI_BASE_URL",
    ),
}


class AgentRunResult(BaseModel):
    success: bool
    summary: str
    steps: list[str] = Field(default_factory=list)
    error: str | None = None
    connected: bool = False
    tool_names: list[str] = Field(default_factory=list)
    run_log_path: str | None = None


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    steps: Annotated[list[str], operator.add]


class DynamicTarget(TypedDict, total=False):
    """Small, request-derived contract used only to stop Planner exploration."""

    text_signals: tuple[str, ...]
    url_signals: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class TargetReachedEvaluation:
    reached: bool
    matched_text_signals: tuple[str, ...] = ()
    matched_url_signals: tuple[str, ...] = ()
    reason: str = ""


TOOL_RESULT_PREVIEW_NAMES = {
    "browser_screenshot",
    "browser_take_screenshot",
    "browser_click",
    "browser_fill_form",
    "browser_type",
    "browser_press_key",
    "browser_select_option",
    "browser_tabs",
    "browser_wait_for",
    "browser_console_messages",
}

SELECTOR_GUARDED_TOOL_NAMES = {
    "browser_click",
    "browser_drag",
    "browser_fill_form",
    "browser_hover",
    "browser_select_option",
    "browser_type",
}

REF_REQUIRED_TOOL_NAMES = {
    "browser_click",
    "browser_drag",
    "browser_fill_form",
    "browser_hover",
    "browser_select_option",
    "browser_type",
}

STATE_CHANGING_BROWSER_TOOL_NAMES = {
    "browser_click",
    "browser_drag",
    "browser_fill_form",
    "browser_press_key",
    "browser_select_option",
    "browser_type",
}

DESTRUCTIVE_EXPLORER_TOOL_NAMES = {
    "browser_click",
    "browser_press_key",
}

PLANNER_LOGIN_EXEMPT_MARKERS = (
    "login",
    "log in",
    "sign in",
    "\u767b\u5f55",
    "\u767b\u9646",
)

PLANNER_DISMISS_EXEMPT_MARKERS = (
    "close",
    "dismiss",
    "got it",
    "later",
    "skip",
    "no thanks",
    "\u5173\u95ed",
    "\u6536\u8d77",
    "\u6700\u5c0f\u5316",
    "\u77e5\u9053\u4e86",
    "\u6211\u77e5\u9053\u4e86",
    "\u4e0d\u518d\u63d0\u793a",
    "\u8df3\u8fc7",
    "\u7a0d\u540e\u518d\u8bf4",
    "\u5c0f\u52a9\u624b",
    "\u52a9\u624b",
    "\u5ba2\u670d",
    "\u5f15\u5bfc",
)

PLANNER_DESTRUCTIVE_LABEL_MARKERS = (
    "delete",
    "remove",
    "save",
    "submit",
    "confirm",
    "approve",
    "publish",
    "enable",
    "disable",
    "create",
    "add",
    "edit",
    "update",
    "upload",
    "download",
    "\u5220\u9664",
    "\u79fb\u9664",
    "\u4fdd\u5b58",
    "\u63d0\u4ea4",
    "\u786e\u8ba4",
    "\u5ba1\u6279",
    "\u53d1\u5e03",
    "\u542f\u7528",
    "\u7981\u7528",
    "\u521b\u5efa",
    "\u65b0\u589e",
    "\u6dfb\u52a0",
    "\u7f16\u8f91",
    "\u4fee\u6539",
    "\u66f4\u65b0",
    "\u4e0a\u4f20",
    "\u4e0b\u8f7d",
)

PLANNER_PRINT_LABEL_MARKERS = (
    "print",
    "printed",
    "ticket print",
    "ticket-print",
    "issue and print",
    "\u6253\u5370",
    "\u51fa\u7968",
    "\u51fa\u7968\u5e76\u6253\u5370",
    "\u7968\u636e\u6253\u5370",
)


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "y",
        "on",
    }


def _env_falsey(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"0", "false", "no", "n", "off"}


def _require_snapshot_refs_for_actions(*, planner_mode: bool = False) -> bool:
    if planner_mode:
        if _env_falsey("PLANNER_REQUIRE_SNAPSHOT_REFS_FOR_ACTIONS"):
            return False
        return True
    return _env_truthy("REQUIRE_SNAPSHOT_REFS_FOR_ACTIONS")


def _tool_timeout_seconds(name: str, *, planner_mode: bool = False) -> int:
    specific = os.getenv(f"{name.upper()}_TIMEOUT_SECONDS", "").strip()
    configured = specific or os.getenv(
        "PLANNER_TOOL_TIMEOUT_SECONDS" if planner_mode else "AGENT_TOOL_TIMEOUT_SECONDS",
        "",
    ).strip()
    if configured.isdigit():
        return max(5, min(180, int(configured)))

    if name == "browser_snapshot":
        return 45 if planner_mode else 30
    return 30 if planner_mode else 20


TOOL_RESULT_FAILURE_PATTERN = re.compile(
    r"(^|[\n\r\"])\s*(error|exception|failed|failure|timeout|timed out)\s*[:：]"
    r"|locator\.[a-z_]+:\s*timeout"
    r"|strict mode violation"
    r"|element is not attached"
    r"|no element found"
    r"|element .* not found"
    r"|invalid element",
    flags=re.I,
)

SELECTOR_LIKE_PATTERN = re.compile(
    r"^\s*(css=|xpath=|//|/html\b|#|\.|\[[^\]]+\])"
    r"|\b(?:a|button|div|form|iframe|input|label|li|select|span|textarea)\s*(?:#|\.|\[|:)"
    r"|\[[A-Za-z_:-][\w:.-]*(?:[*^$|~]?=)[^\]]+\]"
    r"|:(?:has|has-text|nth-child|nth-of-type|text|visible)\b"
    r"|/[A-Za-z][\w:-]*(?:/|$)"
    r"|@[A-Za-z_:-][\w:.-]*",
    flags=re.I,
)
SNAPSHOT_REF_PATTERN = re.compile(r"^\s*(?:\[?ref=)?(?P<ref>[A-Za-z][A-Za-z0-9_-]*\d+)\]?\s*$")


def _compact_log_preview(text: str, *, max_length: int = 700) -> str:
    compacted = re.sub(r"\s+", " ", text).strip()
    if len(compacted) > max_length:
        return compacted[: max_length - 3] + "..."
    return compacted


def _tool_result_indicates_failure(content: str) -> bool:
    normalized = content.replace("\\n", "\n").replace("\\r", "\r")
    return bool(TOOL_RESULT_FAILURE_PATTERN.search(normalized))


def _should_log_tool_result(name: str, content: str) -> bool:
    return name in TOOL_RESULT_PREVIEW_NAMES or _tool_result_indicates_failure(content)


def _dict_has_ref(value: dict[str, Any]) -> bool:
    ref = value.get("ref")
    if isinstance(ref, str) and bool(ref.strip()):
        return True
    # Playwright MCP versions expose accessibility snapshot references either as
    # `ref` or as the `target` argument. The latter is still a snapshot ref, not
    # a selector, when it is an exact token such as e42 or [ref=e42].
    target = value.get("target")
    return isinstance(target, str) and SNAPSHOT_REF_PATTERN.fullmatch(target) is not None


def _has_ref(value: Any) -> bool:
    if isinstance(value, dict):
        if _dict_has_ref(value):
            return True
        return any(_has_ref(child) for child in value.values())

    if isinstance(value, list):
        return any(_has_ref(item) for item in value)

    return False


def _fill_form_fields_missing_refs(args: dict[str, Any]) -> list[str]:
    fields = args.get("fields")
    if not isinstance(fields, list):
        return ["fields"]

    missing: list[str] = []
    for index, field in enumerate(fields, start=1):
        if not isinstance(field, dict) or not _dict_has_ref(field):
            name = ""
            if isinstance(field, dict):
                name = str(field.get("name") or field.get("target") or field.get("element") or "")
            missing.append(name or f"field {index}")
    return missing


def _selector_like_args(value: Any, *, parent_has_ref: bool = False) -> list[str]:
    if isinstance(value, dict):
        has_ref = parent_has_ref or _dict_has_ref(value)
        suspicious: list[str] = []
        for key, child in value.items():
            key_text = str(key).lower()
            if key_text == "value":
                continue
            if isinstance(child, str) and not has_ref and SELECTOR_LIKE_PATTERN.search(child):
                suspicious.append(child)
                continue
            suspicious.extend(_selector_like_args(child, parent_has_ref=has_ref))
        return suspicious

    if isinstance(value, list):
        suspicious = []
        for item in value:
            suspicious.extend(_selector_like_args(item, parent_has_ref=parent_has_ref))
        return suspicious

    return []


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [item for child in value.values() for item in _string_values(child)]
    if isinstance(value, list):
        return [item for child in value for item in _string_values(child)]
    return []


def _blocked_selector_tool_call(name: str, args: dict[str, Any]) -> str | None:
    if name not in SELECTOR_GUARDED_TOOL_NAMES:
        return None

    selector_like = _selector_like_args(args)
    if not selector_like:
        return None

    preview = ", ".join(_compact_log_preview(item, max_length=120) for item in selector_like[:3])
    return (
        f"Tool {name} was blocked before execution because selector-like target text was used: "
        f"{preview}. CSS, XPath, DOM paths, and Playwright selectors are not allowed in MCP browser "
        "tool arguments. Take a fresh browser_snapshot, use exact visible accessible labels or refs "
        "from that snapshot, and use browser_tabs if the login form opened a popup or new tab."
    )


def _blocked_planner_destructive_tool_call(name: str, args: dict[str, Any]) -> str | None:
    if name not in DESTRUCTIVE_EXPLORER_TOOL_NAMES:
        return None

    joined = " ".join(_string_values(args)).lower()
    if not joined:
        return None

    if any(marker in joined for marker in PLANNER_LOGIN_EXEMPT_MARKERS):
        return None

    if any(marker in joined for marker in PLANNER_DISMISS_EXEMPT_MARKERS):
        return None

    matched = [marker for marker in PLANNER_DESTRUCTIVE_LABEL_MARKERS if marker in joined]
    if not matched:
        return None

    preview = _compact_log_preview(joined, max_length=180)
    return (
        "Planner Explorer blocked a potentially destructive business action before execution: "
        f"{', '.join(matched[:3])}. Target preview: {preview}. Planner may observe pages and open "
        "read-only views, but it must not create, edit, save, submit, approve, publish, upload, download, "
        "enable/disable, confirm, or delete business data."
    )


def _blocked_planner_print_tool_call(name: str, args: dict[str, Any]) -> str | None:
    if name != "browser_click":
        return None

    joined = " ".join(_string_values(args)).lower()
    if not joined:
        return None

    matched = [marker for marker in PLANNER_PRINT_LABEL_MARKERS if marker in joined]
    if not matched:
        return None

    preview = _compact_log_preview(joined, max_length=180)
    return (
        "Planner Explorer blocked a final print/ticket-printing click before execution: "
        f"{', '.join(matched[:3])}. Target preview: {preview}. Treat the visible print button as "
        "the endpoint, write it as a Generator-compatible click_text step for Runner, and do not "
        "open Chrome/OS print preview during planning."
    )


def _is_planner_dismiss_tool_call(name: str, args: dict[str, Any]) -> bool:
    if name not in DESTRUCTIVE_EXPLORER_TOOL_NAMES:
        return False
    joined = " ".join(_string_values(args)).lower()
    return bool(joined) and any(marker in joined for marker in PLANNER_DISMISS_EXEMPT_MARKERS)


def _blocked_missing_ref_tool_call(name: str, args: dict[str, Any], *, planner_mode: bool = False) -> str | None:
    if not _require_snapshot_refs_for_actions(planner_mode=planner_mode):
        return None

    if name not in REF_REQUIRED_TOOL_NAMES:
        return None

    if name == "browser_fill_form":
        missing_fields = _fill_form_fields_missing_refs(args)
        if not missing_fields:
            return None
        preview = ", ".join(_compact_log_preview(item, max_length=120) for item in missing_fields[:3])
        return (
            f"Tool {name} was blocked before execution because form fields were missing snapshot refs: "
            f"{preview}. Take a fresh browser_snapshot and call browser_fill_form with each field's "
            "exact ref from that snapshot. Do not use placeholder text, translated labels, CSS, or XPath "
            "as the target."
        )

    if _has_ref(args):
        return None

    return (
        f"Tool {name} was blocked before execution because no snapshot ref was provided. Take a fresh "
        "browser_snapshot and retry with the exact ref from that snapshot. Do not use translated labels, "
        "placeholder guesses, CSS, XPath, or generic names as the target."
    )


def _blocked_planner_stale_action_tool_call(
    name: str,
    *,
    snapshot_required_after_action: bool,
    last_state_changing_tool: str,
) -> str | None:
    if not snapshot_required_after_action:
        return None
    if name not in STATE_CHANGING_BROWSER_TOOL_NAMES:
        return None

    previous = last_state_changing_tool or "a prior browser action"
    return (
        f"Tool {name} was blocked before execution because {previous} may have changed the page state. "
        "Take browser_snapshot first and then retry with exact refs from that fresh snapshot. "
        "Do not chain multiple clicks/types/selects from an older accessibility snapshot."
    )


def _tool_timeout_message(name: str, args: dict[str, Any], timeout_seconds: int, *, planner_mode: bool) -> str:
    args_preview = safe_json_dumps(args, max_length=500)
    if planner_mode:
        return (
            f"Planner tool {name} timed out after {timeout_seconds}s with args {args_preview}. "
            "The page state may have changed or the browser/MCP session may be busy. "
            "Recover by taking browser_tabs and a fresh browser_snapshot before any further action; "
            "if that also times out, summarize the route evidence observed so far."
        )
    return (
        f"Tool {name} timed out after {timeout_seconds}s with args {args_preview}. "
        "Do not keep waiting on the same stale page state. Take browser_snapshot/browser_tabs "
        "to recover, or summarize the route observed so far if exploration is blocked."
    )


def _message_text(message: BaseMessage | Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def _tool_call_name(tool_call: Any) -> str:
    return str(getattr(tool_call, "name", None) or tool_call.get("name", ""))


def _tool_call_args(tool_call: Any) -> dict[str, Any]:
    args = getattr(tool_call, "args", None)
    if args is None:
        args = tool_call.get("args", {})
    return args if isinstance(args, dict) else {"input": args}


def _tool_call_id(tool_call: Any) -> str:
    return str(getattr(tool_call, "id", None) or tool_call.get("id", "tool-call"))


def _last_ai_has_tools(state: AgentState) -> Literal["tools", "__end__"]:
    last = state["messages"][-1]
    tool_calls = getattr(last, "tool_calls", None) or []
    return "tools" if tool_calls else "__end__"


def _tool_call_signature(tool_call: Any) -> str:
    name = _tool_call_name(tool_call)
    args = safe_json_dumps(_tool_call_args(tool_call), max_length=700)
    args = re.sub(r'"ref"\s*:\s*"[^"]+"', '"ref":"<ref>"', args)
    args = re.sub(r'"element"\s*:\s*"[^"]+"', '"element":"<element>"', args)
    return f"{name}:{args}"


def _snapshot_state_fingerprint(content: str) -> str:
    """Fingerprint semantic page state without volatile Playwright refs."""

    normalized = re.sub(r"\[ref=[^\]]+\]", "[ref=<ref>]", content or "")
    normalized = re.sub(r'"ref"\s*:\s*"[^"]+"', '"ref":"<ref>"', normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


_TARGET_PRIMARY_SNAPSHOT_ROLES = frozenset(
    {
        "alert",
        "article",
        "dialog",
        "heading",
        "main",
        "region",
        "status",
        "tabpanel",
    }
)
_TARGET_SUPPORTING_SNAPSHOT_ROLES = frozenset(
    {
        "button",
        "cell",
        "checkbox",
        "columnheader",
        "combobox",
        "grid",
        "listbox",
        "option",
        "radio",
        "row",
        "rowheader",
        "searchbox",
        "spinbutton",
        "table",
        "textbox",
    }
)
_SNAPSHOT_ROLE_LINE_PATTERN = re.compile(r"^\s*-\s*(?P<role>[A-Za-z]+)\b(?P<body>.*)$")
_SNAPSHOT_PAGE_URL_PATTERN = re.compile(r"(?:^|\n)\s*-?\s*Page URL:\s*(?P<url>[^\s\\\"]+)", re.I)
_SNAPSHOT_PAGE_TITLE_PATTERN = re.compile(r"(?:^|\n)\s*-?\s*Page Title:\s*(?P<title>[^\n]+)", re.I)


def _target_reached_mode(configured: str | None = None) -> Literal["off", "shadow", "hard"]:
    value = configured if configured is not None else os.getenv("PLANNER_TARGET_REACHED_MODE", "hard")
    normalized = value.strip().lower()
    if normalized == "off":
        return "off"
    if normalized == "shadow":
        return "shadow"
    if normalized == "hard":
        return "hard"
    return "shadow"


def _normalize_target_match_text(value: str) -> str:
    normalized = value.replace("\\n", "\n").replace("\\r", "\r").replace('\\"', '"')
    normalized = normalized.casefold()
    normalized = re.sub(r"[\s\u00a0]+", "", normalized)
    return normalized.strip("`'\"“”‘’「」『』:：,，.;；()（）[]【】")


def _target_signal_is_specific(value: str) -> bool:
    normalized = _normalize_target_match_text(value)
    if len(normalized) < 4:
        return False
    if re.search(r"[\u3400-\u9fff]", normalized):
        return len(normalized) >= 4
    return len(re.sub(r"[^a-z0-9]", "", normalized)) >= 8


def _explicit_target_url_matches(signal: str, current_url: str) -> bool:
    """Require an exact request-derived URL or hash route, never a prefix hit."""

    expected = (signal or "").strip().rstrip("/").casefold()
    observed = (current_url or "").strip().rstrip("/").casefold()
    if not expected or not observed:
        return False
    if expected.startswith("#/"):
        if "#" not in observed:
            return False
        observed = "#" + observed.split("#", 1)[1]
    return observed == expected


def _snapshot_target_evidence(
    snapshot: str,
) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return URL/title/primary/tabular text; navigation/control roles are excluded."""

    readable = (snapshot or "").replace("\\n", "\n").replace("\\r", "\r").replace('\\"', '"')
    url_match = _SNAPSHOT_PAGE_URL_PATTERN.search(readable)
    current_url = url_match.group("url").rstrip("'\",}") if url_match else ""

    titles: list[str] = []
    title_match = _SNAPSHOT_PAGE_TITLE_PATTERN.search(readable)
    if title_match:
        titles.append(title_match.group("title").rstrip("'\",}"))

    primary: list[str] = []
    supporting: list[str] = []
    for line in readable.splitlines():
        match = _SNAPSHOT_ROLE_LINE_PATTERN.match(line)
        if not match:
            continue
        role = match.group("role").lower()
        body = match.group("body")
        if role in _TARGET_PRIMARY_SNAPSHOT_ROLES:
            primary.append(body)
        elif role in _TARGET_SUPPORTING_SNAPSHOT_ROLES:
            supporting.append(body)

    return current_url, tuple(titles), tuple(primary), tuple(supporting)


def _evaluate_dynamic_target_reached(
    target: DynamicTarget | dict[str, Any] | None,
    snapshot: str,
) -> TargetReachedEvaluation:
    """Deterministically match a request-derived target against one fresh snapshot.

    A single navigation item, menu item, link, tab, or button is intentionally not
    evidence because those roles are never included by ``_snapshot_target_evidence``.
    """

    if not target or not snapshot.strip():
        return TargetReachedEvaluation(reached=False, reason="missing target or snapshot")

    text_signals = tuple(
        str(item).strip()
        for item in target.get("text_signals", ())
        if str(item).strip()
    )
    url_signals = tuple(
        str(item).strip()
        for item in target.get("url_signals", ())
        if str(item).strip()
    )
    if not text_signals and not url_signals:
        return TargetReachedEvaluation(reached=False, reason="no request-derived target signals")

    current_url, title_evidence, primary_evidence, supporting_evidence = _snapshot_target_evidence(snapshot)
    normalized_titles = tuple(_normalize_target_match_text(item) for item in title_evidence)
    normalized_primary = tuple(_normalize_target_match_text(item) for item in primary_evidence)
    normalized_supporting = tuple(_normalize_target_match_text(item) for item in supporting_evidence)

    matched_primary: list[str] = []
    matched_titles: list[str] = []
    matched_supporting: list[str] = []
    for signal in text_signals:
        normalized_signal = _normalize_target_match_text(signal)
        if not normalized_signal:
            continue
        if any(normalized_signal in evidence for evidence in normalized_primary):
            matched_primary.append(signal)
        elif any(normalized_signal in evidence for evidence in normalized_titles):
            matched_titles.append(signal)
        elif any(normalized_signal in evidence for evidence in normalized_supporting):
            matched_supporting.append(signal)

    matched_urls = tuple(
        signal for signal in url_signals if _explicit_target_url_matches(signal, current_url)
    )
    matched_text = tuple(dict.fromkeys([*matched_primary, *matched_titles, *matched_supporting]))

    if matched_urls and not text_signals:
        return TargetReachedEvaluation(
            reached=True,
            matched_url_signals=matched_urls,
            reason="explicit target URL exactly matched the fresh browser snapshot",
        )

    if matched_urls and (matched_primary or matched_titles):
        return TargetReachedEvaluation(
            reached=True,
            matched_text_signals=matched_text,
            matched_url_signals=matched_urls,
            reason="explicit target URL and primary semantic evidence matched",
        )

    if len(matched_text) >= 2 and (matched_primary or (matched_titles and matched_supporting)):
        return TargetReachedEvaluation(
            reached=True,
            matched_text_signals=matched_text,
            matched_url_signals=matched_urls,
            reason="multiple independent target signals matched with primary semantic evidence",
        )

    if (
        len(matched_supporting) >= 2
        and any(_target_signal_is_specific(signal) for signal in matched_supporting)
    ):
        return TargetReachedEvaluation(
            reached=True,
            matched_text_signals=matched_text,
            matched_url_signals=matched_urls,
            reason="multiple independent target signals matched non-navigation semantic controls",
        )

    if (
        len(text_signals) == 1
        and len(matched_primary) == 1
        and _target_signal_is_specific(matched_primary[0])
    ):
        return TargetReachedEvaluation(
            reached=True,
            matched_text_signals=tuple(matched_primary),
            matched_url_signals=matched_urls,
            reason="one specific request target matched a primary semantic role",
        )

    return TargetReachedEvaluation(
        reached=False,
        matched_text_signals=matched_text,
        matched_url_signals=matched_urls,
        reason="target evidence was absent, weak, or navigation/control-only",
    )


def _target_reached_step(evaluation: TargetReachedEvaluation, *, mode: str, source: str) -> str:
    matched = ", ".join(evaluation.matched_text_signals[:4])
    return redact_sensitive_text(
        f"Planner Dynamic TargetReached {mode} match ({source or 'current requirement'}): "
        f"{evaluation.reason}; matched={matched or '<none>'}."
    )


def _target_reached_stop_reason(evaluation: TargetReachedEvaluation) -> str:
    return (
        "deterministic Dynamic TargetReached matched the current requirement against the latest fresh "
        f"browser snapshot ({evaluation.reason}); produce the Planner plan from the accumulated evidence"
    )


def _forced_final_prompt(
    *,
    reason: str,
    recent_steps: list[str],
    final_answer_instruction: str,
) -> str:
    lines = [
        "Stop calling tools now.",
        f"Reason: {reason}",
        "",
        "Use the observations and tool results already present in this conversation.",
        "Do not request another browser/tool action.",
    ]
    if recent_steps:
        lines.extend(
            [
                "",
                "Recent agent/tool steps:",
                *[f"- {redact_sensitive_text(step)}" for step in recent_steps[-16:]],
            ]
        )
    if final_answer_instruction.strip():
        lines.extend(["", final_answer_instruction.strip()])
    return "\n".join(lines)


def _messages_token_count(messages: list[BaseMessage]) -> int:
    return sum(estimate_text_tokens(_message_text(message)) + 16 for message in messages)


def _recent_message_tail(messages: list[BaseMessage], *, prefix_end: int, count: int) -> list[BaseMessage]:
    tail_start = max(prefix_end, len(messages) - count)
    while tail_start > prefix_end and isinstance(messages[tail_start], ToolMessage):
        tail_start -= 1
    return messages[tail_start:]


def _compact_graph_messages(
    messages: list[BaseMessage],
    *,
    steps: list[str],
    final_answer_instruction: str = "",
) -> tuple[list[BaseMessage], list[str]]:
    stage = "planner" if final_answer_instruction else "full_agent"
    target = context_target_tokens(stage)
    hard = context_hard_tokens(stage)
    original_tokens = _messages_token_count(messages)
    if original_tokens <= target or len(messages) <= 4:
        return messages, []

    prefix_indexes: list[int] = []
    for index, message in enumerate(messages):
        if isinstance(message, SystemMessage):
            prefix_indexes.append(index)
            continue
        if isinstance(message, HumanMessage):
            prefix_indexes.append(index)
            break
        break
    if not prefix_indexes:
        prefix_indexes = [0]
    prefix_end = max(prefix_indexes) + 1
    prefix = [messages[index] for index in sorted(set(prefix_indexes))]

    selected_tail: list[BaseMessage] = []
    compacted_messages: list[BaseMessage] = []
    omitted: list[BaseMessage] = []
    for tail_count in (10, 8, 6, 4, 2):
        selected_tail = _recent_message_tail(messages, prefix_end=prefix_end, count=tail_count)
        tail_start = len(messages) - len(selected_tail)
        omitted = messages[prefix_end:tail_start]
        summary = _build_graph_history_summary(
            omitted,
            steps=steps,
            original_tokens=original_tokens,
            target_tokens=target,
            hard_tokens=hard,
        )
        compacted_messages = [*prefix, HumanMessage(content=summary), *selected_tail]
        if _messages_token_count(compacted_messages) <= hard or tail_count == 2:
            break

    compacted_tokens = _messages_token_count(compacted_messages)
    return compacted_messages, [
        (
            "Planner conversation history compacted before model call: "
            f"~{original_tokens} -> ~{compacted_tokens} tokens; "
            f"omitted {len(omitted)} earlier messages, kept {len(selected_tail)} recent messages."
        )
    ]


def _build_graph_history_summary(
    omitted: list[BaseMessage],
    *,
    steps: list[str],
    original_tokens: int,
    target_tokens: int,
    hard_tokens: int,
) -> str:
    lines = [
        "Conversation history was compacted before this model call.",
        f"Original conversation estimate: ~{original_tokens} tokens.",
        f"Context budget: target {target_tokens}, hard {hard_tokens}.",
        f"Omitted earlier messages: {len(omitted)}.",
        "",
        "Important prior agent/tool activity summary:",
    ]
    recent_steps = [redact_sensitive_text(step) for step in steps[-24:]]
    if recent_steps:
        lines.extend(f"- {step}" for step in recent_steps)
    else:
        lines.append("- No prior step log was available.")

    tool_summaries: list[str] = []
    for message in omitted:
        if isinstance(message, ToolMessage):
            name = str(getattr(message, "name", "") or "tool")
            text = compact_text(_message_text(message), 450, mode="head")
            tool_summaries.append(f"- {name}: {text}")
        elif isinstance(message, AIMessage):
            calls = list(getattr(message, "tool_calls", None) or [])
            if calls:
                names = ", ".join(_tool_call_name(call) for call in calls[:6])
                tool_summaries.append(f"- Assistant requested tools: {names}")

    if tool_summaries:
        lines.extend(["", "Compacted earlier browser/tool observations:"])
        lines.extend(tool_summaries[-16:])
    lines.extend(
        [
            "",
            "Use the retained recent messages for exact current refs and the summary above for older route context.",
        ]
    )
    return "\n".join(lines)


def _normalize_provider(provider: str | None = None) -> str:
    provider_id = (provider or os.getenv("LLM_PROVIDER") or "openai").strip().lower()
    provider_key = re.sub(r"[^a-z0-9]+", "_", provider_id).strip("_")
    if provider_key.startswith("openal"):
        provider_key = "openai" + provider_key[len("openal") :]
    if provider_key in {
        "openai_http",
        "openai_compatible_http",
        "http_openai",
        "openai_compatible",
        "openai_compatible_api",
    }:
        return "openai_http"
    if "openai" in provider_key and "http" in provider_key:
        return "openai_http"
    if provider_id in {"alibaba", "dashscope", "tongyi", "qwen"}:
        return "qwen"
    if provider_id in {"bytedance", "volcengine", "ark", "doubao"}:
        return "doubao"
    if provider_id in {"moonshot", "kimi"}:
        return "kimi"
    if provider_id in {"bigmodel", "zhipu", "zhipuai", "glm"}:
        return "zhipu"
    if provider_id in {"qianfan", "wenxin", "ernie", "baidu"}:
        return "baidu"
    if provider_id in {"hunyuan", "tencent"}:
        return "tencent"
    return provider_id


def _provider_spec(provider: str | None = None) -> LLMProviderSpec:
    provider_id = _normalize_provider(provider)
    try:
        return LLM_PROVIDER_SPECS[provider_id]
    except KeyError as exc:
        supported = ", ".join(LLM_PROVIDER_SPECS)
        raise ValueError(f"Unsupported LLM_PROVIDER {provider_id!r}. Supported values: {supported}") from exc


def _first_env(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value and value.strip():
            return value.strip()
    return None


def _provider_label(provider: str | None = None) -> str:
    try:
        return _provider_spec(provider).label
    except ValueError:
        return str(provider or os.getenv("LLM_PROVIDER") or "LLM")


def llm_provider_ids() -> list[str]:
    return list(LLM_PROVIDER_SPECS)


def llm_provider_label(provider: str) -> str:
    return _provider_spec(provider).label


def configured_llm_provider() -> str:
    return _provider_spec().id


def default_model_for_provider(provider: str) -> str:
    spec = _provider_spec(provider)
    return _configured_model_for_spec(spec) or spec.default_model


def key_envs_for_provider(provider: str) -> tuple[str, ...]:
    return _provider_spec(provider).api_key_envs


def base_url_for_provider(provider: str) -> str | None:
    spec = _provider_spec(provider)
    if spec.base_url_env:
        configured = os.getenv(spec.base_url_env, "").strip()
        if configured:
            return configured
    if spec.id == "openai_http":
        configured = os.getenv("OPENAI_BASE_URL", "").strip()
        if configured:
            return configured
    return spec.default_base_url


def _configured_model_for_spec(spec: LLMProviderSpec) -> str:
    configured = os.getenv(spec.model_env, "").strip()
    if configured:
        return configured
    if spec.id == "openai_http":
        return os.getenv("OPENAI_MODEL", "").strip()
    return ""


def _model_name(spec: LLMProviderSpec, model_override: str | None = None) -> str:
    model_name = (model_override or "").strip()
    if not model_name:
        model_name = _configured_model_for_spec(spec)
    if not model_name:
        model_name = spec.default_model
    if not model_name:
        raise RuntimeError(f"Missing {spec.label} model name. Set {spec.model_env} in .env.")
    return model_name


def _create_model(provider: str | None = None, model_override: str | None = None) -> Any:
    spec = _provider_spec(provider)
    model_name = _model_name(spec, model_override)
    api_key = _first_env(spec.api_key_envs)

    if spec.kind == "gemini":
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
        except ImportError as exc:
            raise RuntimeError(
                "Missing Gemini dependency. Run: .venv\\Scripts\\python.exe -m pip install -r requirements.txt"
            ) from exc

        return ChatGoogleGenerativeAI(
            model=model_name,
            temperature=0,
            google_api_key=api_key,
        )

    if spec.kind == "openai_http":
        from .openai_http import (
            OpenAICompatibleHTTPChatModel,
            openai_http_auth_scheme,
            openai_http_timeout_seconds,
        )

        base_url = base_url_for_provider(spec.id)
        if not base_url:
            raise RuntimeError("Missing OpenAI-compatible HTTP base URL. Set OPENAI_HTTP_BASE_URL or OPENAI_BASE_URL in .env.")
        if not api_key:
            key_names = " or ".join(spec.api_key_envs)
            raise RuntimeError(f"Missing {key_names}. Add the OpenAI-compatible HTTP API key to .env.")

        return OpenAICompatibleHTTPChatModel(
            model=model_name,
            base_url=base_url,
            api_key=api_key,
            temperature=0,
            auth_scheme=openai_http_auth_scheme(),
            timeout_seconds=openai_http_timeout_seconds(),
        )

    kwargs: dict[str, Any] = {
        "model": model_name,
        "temperature": 0,
    }
    if api_key:
        kwargs["api_key"] = api_key

    base_url = base_url_for_provider(spec.id)
    if base_url:
        kwargs["base_url"] = base_url

    return ChatOpenAI(**kwargs)


def _validate_model_config(provider: str | None = None, model_override: str | None = None) -> None:
    spec = _provider_spec(provider)
    _model_name(spec, model_override)

    if not _first_env(spec.api_key_envs):
        key_names = " or ".join(spec.api_key_envs)
        raise RuntimeError(f"Missing {key_names}. Add the {spec.label} API key to .env.")

    if spec.kind in {"openai_compatible", "openai_http"} and not base_url_for_provider(spec.id):
        raise RuntimeError(
            f"Missing {spec.label} OpenAI-compatible base URL. Set {spec.base_url_env} in .env."
        )


def _build_user_message(instruction: str, initial_url: str | None) -> str:
    lines = []
    if initial_url:
        lines.append(f"Initial URL: {initial_url}")
    lines.append(f"User instruction: {instruction.strip()}")
    lines.append(
        "Use the available Playwright MCP tools in the current session. "
        "Take a snapshot before interacting with page elements."
    )
    return "\n".join(lines)


def _build_graph(
    tools: list[Any],
    provider: str | None = None,
    model: str | None = None,
    *,
    block_destructive_actions: bool = False,
    max_tool_calls: int | None = None,
    max_repeated_tool_calls: int = 3,
    max_tool_failures: int | None = None,
    final_answer_instruction: str = "",
    dynamic_target: DynamicTarget | dict[str, Any] | None = None,
    initial_snapshot: str = "",
    target_reached_mode: str | None = None,
):
    tool_by_name = {str(getattr(tool, "name", "")): tool for tool in tools}
    base_model = _create_model(provider, model)
    chat_model = base_model.bind_tools(tools)
    tool_call_count = 0
    tool_failure_count = 0
    last_tool_signature = ""
    repeated_tool_signature_count = 0
    planner_mode = bool(final_answer_instruction) or block_destructive_actions
    resolved_target_reached_mode = _target_reached_mode(target_reached_mode) if planner_mode else "off"
    target_source = str((dynamic_target or {}).get("source", "current requirement"))
    initial_target_evaluation = _evaluate_dynamic_target_reached(dynamic_target, initial_snapshot)
    forced_stop_reason = (
        _target_reached_stop_reason(initial_target_evaluation)
        if resolved_target_reached_mode == "hard" and initial_target_evaluation.reached
        else ""
    )
    initial_target_step_pending = (
        initial_target_evaluation.reached and resolved_target_reached_mode != "off"
    )
    snapshot_required_after_action = False
    last_state_changing_tool = ""
    last_snapshot_fingerprint = ""
    repeated_snapshot_state_count = 0

    async def call_model(state: AgentState) -> dict[str, Any]:
        nonlocal forced_stop_reason, last_tool_signature, repeated_tool_signature_count, tool_call_count
        nonlocal initial_target_step_pending
        model_messages, compaction_steps = _compact_graph_messages(
            list(state["messages"]),
            steps=list(state.get("steps", [])),
            final_answer_instruction=final_answer_instruction,
        )
        if forced_stop_reason:
            reason = forced_stop_reason
            forced_stop_reason = ""
            response = await base_model.ainvoke(
                [
                    *model_messages,
                    HumanMessage(
                        content=_forced_final_prompt(
                            reason=reason,
                            recent_steps=list(state.get("steps", [])),
                            final_answer_instruction=final_answer_instruction,
                        )
                    ),
                ]
            )
            preview = _message_text(response).strip()
            steps = [*compaction_steps]
            if initial_target_step_pending:
                steps.append(
                    _target_reached_step(
                        initial_target_evaluation,
                        mode=resolved_target_reached_mode,
                        source=target_source,
                    )
                )
                initial_target_step_pending = False
            steps.append(f"Agent stopped tool loop: {reason}")
            if preview:
                steps.append(f"Agent final answer after tool-loop guard: {redact_sensitive_text(preview[:500])}")
            return {"messages": [response], "steps": steps}

        response = await chat_model.ainvoke(model_messages)
        steps: list[str] = [*compaction_steps]
        if initial_target_step_pending:
            steps.append(
                _target_reached_step(
                    initial_target_evaluation,
                    mode=resolved_target_reached_mode,
                    source=target_source,
                )
            )
            initial_target_step_pending = False
        tool_calls = list(getattr(response, "tool_calls", None) or [])
        if tool_calls:
            projected_tool_call_count = tool_call_count + len(tool_calls)
            signatures = [_tool_call_signature(tool_call) for tool_call in tool_calls]
            if len(signatures) == 1 and signatures[0] == last_tool_signature:
                repeated_tool_signature_count += 1
            else:
                repeated_tool_signature_count = 1
                last_tool_signature = signatures[-1]

            stop_reason = ""
            if max_tool_calls is not None and projected_tool_call_count > max_tool_calls:
                stop_reason = (
                    f"tool-call budget reached ({tool_call_count}/{max_tool_calls}); "
                    "the next tool call was blocked so the agent can produce a final answer"
                )
            elif max_repeated_tool_calls and repeated_tool_signature_count > max_repeated_tool_calls:
                stop_reason = (
                    f"repeated tool call detected ({repeated_tool_signature_count} repeats of "
                    f"{signatures[-1][:160]})"
                )

            if stop_reason:
                response = await base_model.ainvoke(
                    [
                        *model_messages,
                        HumanMessage(
                            content=_forced_final_prompt(
                                reason=stop_reason,
                                recent_steps=list(state.get("steps", [])),
                                final_answer_instruction=final_answer_instruction,
                            )
                        ),
                    ]
                )
                preview = _message_text(response).strip()
                steps.append(f"Agent stopped tool loop: {stop_reason}")
                if preview:
                    steps.append(f"Agent final answer after tool-loop guard: {redact_sensitive_text(preview[:500])}")
                return {"messages": [response], "steps": steps}

            tool_call_count = projected_tool_call_count

        for tool_call in tool_calls:
            name = _tool_call_name(tool_call)
            args = _tool_call_args(tool_call)
            steps.append(f"Agent planned tool call: {name} {safe_json_dumps(args)}")
        if not steps:
            preview = _message_text(response).strip()
            if preview:
                steps.append(f"Agent final answer: {redact_sensitive_text(preview[:500])}")
        return {"messages": [response], "steps": steps}

    async def call_tools(state: AgentState) -> dict[str, Any]:
        nonlocal forced_stop_reason, tool_failure_count
        nonlocal snapshot_required_after_action, last_state_changing_tool
        nonlocal last_snapshot_fingerprint, repeated_snapshot_state_count
        last_message = state["messages"][-1]
        tool_calls = getattr(last_message, "tool_calls", None) or []
        tool_messages: list[ToolMessage] = []
        steps: list[str] = []
        hard_target_reached = False

        for tool_call in tool_calls:
            name = _tool_call_name(tool_call)
            args = _tool_call_args(tool_call)
            call_id = _tool_call_id(tool_call)
            tool = tool_by_name.get(name)

            if hard_target_reached:
                content = (
                    f"Tool {name} was skipped because Dynamic TargetReached already matched the latest "
                    "fresh browser snapshot in this tool batch."
                )
                steps.append(content)
                tool_messages.append(
                    ToolMessage(
                        content=content,
                        name=name,
                        tool_call_id=call_id,
                    )
                )
                continue

            if tool is None:
                content = f"Tool {name} is not available or was filtered by the safety policy."
                steps.append(content)
            else:
                blocked_reason = (
                    _blocked_selector_tool_call(name, args)
                    or (
                        _blocked_planner_stale_action_tool_call(
                            name,
                            snapshot_required_after_action=snapshot_required_after_action,
                            last_state_changing_tool=last_state_changing_tool,
                        )
                        if planner_mode
                        else None
                    )
                    or _blocked_missing_ref_tool_call(name, args, planner_mode=planner_mode)
                    or (
                        _blocked_planner_print_tool_call(name, args)
                        if final_answer_instruction
                        else None
                    )
                    or (
                        _blocked_planner_destructive_tool_call(name, args)
                        if block_destructive_actions
                        else None
                    )
                )
                if blocked_reason:
                    content = blocked_reason
                    steps.append(redact_sensitive_text(f"Tool blocked: {name} {blocked_reason}"))
                    tool_failure_count += 1
                else:
                    steps.append(f"Calling tool: {name} {safe_json_dumps(args)}")
                    timeout_seconds = _tool_timeout_seconds(
                        name,
                        planner_mode=planner_mode,
                    )
                    try:
                        if hasattr(tool, "ainvoke"):
                            result = await asyncio.wait_for(tool.ainvoke(args), timeout=timeout_seconds)
                        else:
                            result = await asyncio.wait_for(
                                asyncio.to_thread(tool.invoke, args),
                                timeout=timeout_seconds,
                            )
                        content = safe_json_dumps(result, max_length=8000)
                        if _tool_result_indicates_failure(content):
                            steps.append(f"Tool returned failure: {name} {_compact_log_preview(content)}")
                            tool_failure_count += 1
                            if planner_mode and name in STATE_CHANGING_BROWSER_TOOL_NAMES:
                                snapshot_required_after_action = True
                                last_state_changing_tool = name
                        else:
                            steps.append(f"Tool completed: {name}")
                            if planner_mode and name == "browser_snapshot":
                                snapshot_required_after_action = False
                                last_state_changing_tool = ""
                                target_evaluation = _evaluate_dynamic_target_reached(dynamic_target, content)
                                if target_evaluation.reached and resolved_target_reached_mode != "off":
                                    steps.append(
                                        _target_reached_step(
                                            target_evaluation,
                                            mode=resolved_target_reached_mode,
                                            source=target_source,
                                        )
                                    )
                                    if resolved_target_reached_mode == "hard":
                                        forced_stop_reason = _target_reached_stop_reason(target_evaluation)
                                        hard_target_reached = True
                                snapshot_fingerprint = _snapshot_state_fingerprint(content)
                                if snapshot_fingerprint and snapshot_fingerprint == last_snapshot_fingerprint:
                                    repeated_snapshot_state_count += 1
                                else:
                                    last_snapshot_fingerprint = snapshot_fingerprint
                                    repeated_snapshot_state_count = 1 if snapshot_fingerprint else 0
                                if repeated_snapshot_state_count >= 3 and not forced_stop_reason:
                                    forced_stop_reason = (
                                        "page-state progress guard reached after three equivalent fresh snapshots; "
                                        "the Planner must recognize the stable target page if its requested signals are present, "
                                        "or record the concrete blocker, instead of attempting more equivalent exploration"
                                    )
                                    steps.append(
                                        "Planner page-state progress guard detected three equivalent fresh snapshots."
                                    )
                            elif planner_mode and name in STATE_CHANGING_BROWSER_TOOL_NAMES:
                                snapshot_required_after_action = True
                                last_state_changing_tool = name
                            if block_destructive_actions and _is_planner_dismiss_tool_call(name, args):
                                content = (
                                    f"{content}\n\nPlanner note: a safe overlay dismissal control was clicked. "
                                    "Take a fresh browser_snapshot next, then continue the requested route."
                                )
                                steps.append("Planner dismissed a safe overlay; next step should be a fresh browser_snapshot.")
                            if _should_log_tool_result(name, content):
                                steps.append(f"Tool result: {name} {_compact_log_preview(content)}")
                    except (asyncio.TimeoutError, TimeoutError):
                        content = _tool_timeout_message(name, args, timeout_seconds, planner_mode=planner_mode)
                        steps.append(redact_sensitive_text(content))
                        tool_failure_count += 1
                        if planner_mode and name in STATE_CHANGING_BROWSER_TOOL_NAMES:
                            snapshot_required_after_action = True
                            last_state_changing_tool = name
                    except Exception as exc:
                        content = f"Tool {name} failed: {type(exc).__name__}: {exc}"
                        steps.append(redact_sensitive_text(content))
                        tool_failure_count += 1

            tool_messages.append(
                ToolMessage(
                    content=redact_sensitive_text(content),
                    name=name,
                    tool_call_id=call_id,
                )
            )

        if max_tool_failures is not None and tool_failure_count >= max_tool_failures:
            forced_stop_reason = (
                f"tool failure budget reached ({tool_failure_count}/{max_tool_failures}); "
                "the agent must summarize the available evidence instead of retrying tools"
            )

        return {"messages": tool_messages, "steps": steps}

    graph = StateGraph(AgentState)
    graph.add_node("agent", call_model)
    graph.add_node("tools", call_tools)
    graph.set_entry_point("agent")
    graph.add_conditional_edges(
        "agent",
        _last_ai_has_tools,
        {"tools": "tools", "__end__": END},
    )
    graph.add_edge("tools", "agent")
    return graph.compile()


def _simplified_traceback(exc: BaseException) -> str:
    formatted = traceback.format_exception(type(exc), exc, exc.__traceback__)
    return redact_sensitive_text("".join(formatted[-12:]))


def _exception_leaf_messages(exc: BaseException, *, limit: int = 5) -> list[str]:
    messages: list[str] = []
    for nested in _walk_exceptions(exc):
        if nested is exc and isinstance(nested, BaseExceptionGroup):
            continue

        text = redact_sensitive_text(str(nested).strip())
        if not text:
            continue

        item = f"{type(nested).__name__}: {text}"
        if item not in messages:
            messages.append(item)
        if len(messages) >= limit:
            break

    return messages


def _diagnostic_error_message(exc: BaseException, provider: str | None = None, *, stage: str = "agent") -> str:
    known_error = _known_error_message(exc, provider, stage=stage)
    if known_error:
        return known_error

    if isinstance(exc, BaseExceptionGroup):
        leaf_messages = _exception_leaf_messages(exc)
        if leaf_messages:
            return "Multiple async tasks failed: " + " | ".join(leaf_messages)

    message = str(exc).strip()
    if message:
        return redact_sensitive_text(message)

    return _simplified_traceback(exc)


def _walk_exceptions(exc: BaseException) -> list[BaseException]:
    seen: set[int] = set()
    stack = [exc]
    walked: list[BaseException] = []

    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        walked.append(current)

        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)

    return walked


def _exception_name(exc: BaseException) -> str:
    exc_type = type(exc)
    return f"{exc_type.__module__}.{exc_type.__name__}"


def _planner_timeout_detail(text: str) -> str | None:
    lower_text = text.lower()
    if not any(
        marker in lower_text
        for marker in (
            "planner preflight tool",
            "planner setup tool",
            "planner tool",
        )
    ):
        return None
    if "timed out" not in lower_text and "timeout" not in lower_text:
        return None
    return redact_sensitive_text(text.strip())


def _known_error_message(exc: BaseException, provider: str | None = None, *, stage: str = "agent") -> str | None:
    provider_label = _provider_label(provider)

    for nested in _walk_exceptions(exc):
        text = str(nested)
        lower_text = text.lower()
        exc_name = _exception_name(nested).lower()

        if "target page, context or browser has been closed" in lower_text or (
            "browser" in lower_text and "closed" in lower_text
        ):
            return (
                "Playwright browser context closed before the Agent finished. This can happen when the "
                "site closes or redirects the page, the MCP browser process exits, or the Agent attempted "
                "to continue after browser teardown. Retry the step; if it repeats, use a smaller plan or "
                "check the browser/MCP terminal output."
            )

        if isinstance(nested, (asyncio.TimeoutError, TimeoutError)) or "timed out" in lower_text:
            if stage in {"planner", "executor", "orchestrator"}:
                planner_detail = _planner_timeout_detail(text)
                if planner_detail:
                    return planner_detail
                return (
                    "A Planner/Playwright MCP operation timed out while exploring the page. This usually means "
                    "the browser tool was waiting on a stale element, a busy page, or a post-overlay state that "
                    "needed a fresh snapshot. Retry with Explorer enabled; for long enterprise flows set "
                    "PLANNER_MAX_TOOL_CALLS=40 and PLANNER_TOOL_TIMEOUT_SECONDS=45."
                )
            if stage == "architect":
                return (
                    f"Test Architect timed out while asking {provider_label} to split the broad requirement. "
                    "Architect does not use Playwright MCP or browser exploration. The Harness may retry or switch "
                    "providers within its configured bounds; the local fallback draft suite remains available for "
                    "bounded downstream validation."
                )
            if stage == "generator":
                return (
                    f"Generator timed out while asking {provider_label} to produce Action DSL from the approved plan. "
                    "This is an LLM/code-generation timeout, not a Playwright MCP exploration timeout. Try a smaller "
                    "plan, disable live verification temporarily, or switch to a faster model/provider."
                )
            if stage == "healer":
                return (
                    f"Healer timed out while asking {provider_label} to repair the generated test from Runner evidence. "
                    "This is an LLM repair timeout, not a Planner browser timeout. Reduce the failure context or switch "
                    "to a faster model/provider."
                )
            return (
                f"The {stage} stage timed out. Check whether this stage was waiting on {provider_label}, "
                "a local browser process, or an external service before retrying."
            )

        if "mcp" in lower_text and any(marker in lower_text for marker in ("closed", "disconnect", "eof", "broken pipe")):
            return (
                "Playwright MCP session disconnected before the Agent finished. The Harness treats this as a "
                "restartable dependency failure and rebuilds the exploration session within its configured bounds."
            )

        if "net::err" in lower_text or any(
            marker in lower_text
            for marker in ("enotfound", "econnreset", "econnrefused", "etimedout", "dns", "certificate")
        ):
            return (
                "The browser could not reliably load the target site. Check network, proxy/VPN, DNS, TLS "
                "certificate interception, or whether the site blocks automated browsers."
            )

        if any(marker in lower_text for marker in ("captcha", "cloudflare", "access denied", "blocked")):
            return (
                "The target site appears to be presenting an anti-automation, captcha, or access-denied "
                "barrier. Planner cannot safely observe the functional page until that barrier is resolved."
            )

        if "google" in exc_name or "gemini" in lower_text:
            if any(marker in lower_text for marker in ("api_key_invalid", "unauthenticated", "permission denied")):
                return "Gemini API key is invalid or lacks permission. Check GEMINI_API_KEY in .env."
            if any(marker in lower_text for marker in ("resource_exhausted", "quota", "rate limit", "429")):
                return "Gemini API quota is exhausted or rate limited. Retry later, or check free quota and limits in Google AI Studio."
            if any(marker in lower_text for marker in ("model", "not found", "invalid_argument")):
                return "Gemini model request failed. Check whether GEMINI_MODEL in .env is available to the current API key."

        if isinstance(nested, RateLimitError):
            if "insufficient_quota" in lower_text or "exceeded your current quota" in lower_text:
                return (
                    f"{provider_label} API quota is exhausted or billing is not enabled for the current project. "
                    "Check billing, usage limits, and the project tied to this API key, then update .env and restart the app."
                )
            return f"{provider_label} API was rate limited. Retry later or reduce request frequency."

        if isinstance(nested, AuthenticationError):
            return f"{provider_label} API key is invalid or revoked. Update .env and restart the app."

        if isinstance(nested, BadRequestError):
            if "model" in lower_text:
                return (
                    f"{provider_label} model request failed. Check whether the model name in .env is available, "
                    "or switch to a model your account can use."
                )
            return f"{provider_label} API request parameters are invalid: {redact_sensitive_text(text)}"

        if isinstance(nested, APIConnectionError):
            return f"Could not connect to {provider_label} API. Check network, proxy, firewall, or base URL configuration."

        if isinstance(nested, APIStatusError):
            if nested.status_code in {401, 403}:
                return f"{provider_label} API key is invalid, lacks permission, or the model is not authorized. Check key and model name in .env."
            if nested.status_code == 429:
                return f"{provider_label} API quota is exhausted or rate limited. Retry later or check console quota."
            if nested.status_code in {400, 404} and "model" in lower_text:
                return f"{provider_label} model does not exist or the current API key cannot use it. Check the model name in .env."
            return f"{provider_label} API returned status {nested.status_code}: {redact_sensitive_text(text)}"

    return None


def _new_run_log_path() -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_dir = RUNS_DIR / timestamp
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir / "run.log"


def _write_run_log(
    path: Path,
    *,
    instruction: str,
    initial_url: str | None,
    provider: str,
    model: str,
    result: AgentRunResult,
) -> None:
    lines = [
        f"started_at={datetime.now().isoformat(timespec='seconds')}",
        f"llm_provider={provider}",
        f"llm_model={model}",
        f"initial_url={initial_url or ''}",
        f"instruction={redact_sensitive_text(instruction)}",
        f"connected={result.connected}",
        f"tools={', '.join(result.tool_names)}",
        "",
        "steps:",
        *[f"- {redact_sensitive_text(step)}" for step in result.steps],
        "",
        f"success={result.success}",
        f"summary={redact_sensitive_text(result.summary)}",
    ]
    if result.error:
        lines.extend(["", "error:", redact_sensitive_text(result.error)])
    path.write_text("\n".join(lines), encoding="utf-8")


async def run_web_test_agent(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
) -> AgentRunResult:
    run_log_path = _new_run_log_path()
    provider_id = "openai"
    model_name = ""
    normalized_url: str | None = initial_url

    try:
        provider_id = _provider_spec(llm_provider).id
        model_name = _model_name(_provider_spec(provider_id), llm_model)
        normalized_url = validate_initial_url(initial_url)

        from .orchestrator import run_test_agent_orchestrator

        orchestration = await run_test_agent_orchestrator(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider_id,
            llm_model=model_name,
        )
        steps = list(orchestration.steps)
        if orchestration.bug_draft:
            steps.append(f"Bug draft title: {orchestration.bug_draft.title}")
            steps.append(f"Bug draft severity: {orchestration.bug_draft.severity}")

        result = AgentRunResult(
            success=orchestration.success,
            summary=redact_sensitive_text(orchestration.summary),
            steps=steps,
            error=orchestration.error,
            connected=orchestration.connected,
            tool_names=orchestration.tool_names,
            run_log_path=str(run_log_path),
        )

    except Exception as exc:
        known_error = _known_error_message(exc, provider_id, stage="orchestrator")
        steps = [f"Run failed: {type(exc).__name__}: {known_error or exc}"]
        result = AgentRunResult(
            success=False,
            summary=known_error or "Run failed before the web automation task could complete.",
            steps=steps,
            error=known_error or _simplified_traceback(exc),
            connected=False,
            tool_names=[],
            run_log_path=str(run_log_path),
        )

    _write_run_log(
        run_log_path,
        instruction=instruction,
        initial_url=normalized_url or initial_url,
        provider=provider_id,
        model=model_name,
        result=result,
    )
    return result
