"""Best-effort deterministic setup execution before Planner exploration."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .action_models import (
    ClickMenuItem,
    ClickSidebarItem,
    ClickText,
    ExpectAnyTextVisible,
    ExpectPageOrPanelContains,
    ExpectTextVisible,
    ExpectUrlContains,
    ExpandSidebarGroup,
    FillField,
    LoginWithFields,
    PressKey,
    Search,
    SelectOption,
)
from .action_schema import parse_action_plan_json
from .browser_preflight import MAX_SNAPSHOT_CHARS
from .env_vars import env_name_from_placeholder
from .post_login_contract import post_login_choice_labels
from .safety import redact_sensitive_text, safe_json_dumps


@dataclass
class PlannerSetupResult:
    steps: list[str] = field(default_factory=list)
    snapshot_text: str = ""
    executed: bool = False
    login_required: bool = False
    login_submitted: bool = False
    post_setup_still_login: bool = False
    setup_blocked: bool = False
    warning: str = ""


def _tool_by_name(mcp: Any, name: str) -> Any | None:
    for tool in getattr(mcp, "tools", []) or []:
        if str(getattr(tool, "name", "")) == name:
            return tool
    return None


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


def _setup_tool_timeout_seconds() -> int:
    return _env_int("PLANNER_SETUP_TOOL_TIMEOUT_SECONDS", 15, minimum=2, maximum=60)


def _login_settle_seconds() -> int:
    return _env_int("PLANNER_SETUP_LOGIN_SETTLE_SECONDS", 8, minimum=0, maximum=30)


def _login_success_timeout_seconds() -> int:
    return _env_int(
        "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS",
        max(_login_settle_seconds(), 30),
        minimum=1,
        maximum=60,
    )


def _login_form_timeout_seconds() -> int:
    return _env_int(
        "PLANNER_SETUP_LOGIN_FORM_TIMEOUT_SECONDS",
        20,
        minimum=2,
        maximum=60,
    )




async def _invoke_tool(tool: Any, args: dict[str, Any]) -> Any:
    name = str(getattr(tool, "name", "") or tool.__class__.__name__ or "unknown_tool")
    timeout_seconds = _setup_tool_timeout_seconds()
    try:
        if hasattr(tool, "ainvoke"):
            result = await asyncio.wait_for(tool.ainvoke(args), timeout=timeout_seconds)
        else:
            result = await asyncio.wait_for(asyncio.to_thread(tool.invoke, args), timeout=timeout_seconds)
        result_text = safe_json_dumps(result, max_length=1600)
        if "### Error" in result_text or "Invalid arguments for tool" in result_text:
            raise RuntimeError(redact_sensitive_text(result_text))
        return result
    except (asyncio.TimeoutError, TimeoutError) as exc:
        args_preview = safe_json_dumps(args, max_length=400)
        message = (
            f"Planner setup tool {name} timed out after {timeout_seconds}s while replaying reusable setup DSL "
            f"with args {args_preview}. This happened before Planner Explorer could observe the target page; "
            "increase PLANNER_SETUP_TOOL_TIMEOUT_SECONDS or verify the platform-supplied prerequisite checkpoint."
        )
        raise TimeoutError(redact_sensitive_text(message)) from exc


def _tool_target_args(tool: Any, *, description: str, target: str) -> dict[str, str]:
    """Support both current Playwright MCP `target` and legacy `ref` schemas."""

    schema = getattr(tool, "args_schema", None)
    try:
        if isinstance(schema, dict):
            properties = schema.get("properties") or {}
        else:
            properties = (schema.model_json_schema().get("properties") or {}) if schema is not None else {}
    except Exception:
        properties = {}
    if "target" in properties:
        return {"element": description, "target": target}
    return {"element": description, "ref": target}


def _tool_uses_target_schema(tool: Any) -> bool:
    return "target" in _tool_target_args(tool, description="probe", target="probe")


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


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _line_ref(line: str) -> str:
    patterns = (
        r"\[ref=([^\]]+)\]",
        r'\bref["\']?\s*[:=]\s*["\']([^"\'\s,}\]]+)',
    )
    for pattern in patterns:
        match = re.search(pattern, line)
        if match:
            return match.group(1).strip()
    return ""


def _find_ref(snapshot_text: str, target: str) -> str:
    normalized_target = _normalize_text(target)
    if not normalized_target:
        return ""
    for line in snapshot_text.splitlines():
        if normalized_target in _normalize_text(line):
            ref = _line_ref(line)
            if ref:
                return ref
    return ""


USERNAME_LABELS = (
    "手机号",
    "手机号码",
    "账号",
    "帐号",
    "账户",
    "帐户",
    "用户名",
    "用户",
    "邮箱",
    "username",
    "user",
    "account",
    "email",
    "mail",
    "phone",
    "mobile",
)
PASSWORD_LABELS = ("密码", "口令", "password", "passwd", "pwd")
CAPTCHA_LABELS = ("图形验证码", "图片验证码", "验证码", "校验码", "captcha", "code")
SMS_CODE_LABELS = ("短信验证码", "手机验证码", "动态码", "短信", "sms", "mobile code", "phone code")
OTP_LABELS = ("动态口令", "一次性口令", "otp", "one-time", "one time")
MFA_CODE_LABELS = ("二次验证", "多因子", "安全码", "mfa", "2fa", "two factor")
LOGIN_BUTTON_LABELS = ("登录", "登陆", "Login", "Sign in", "Log in")
LOGIN_MODE_TOGGLE_LABELS = (
    "手机号登录",
    "手机登录",
    "验证码登录",
    "短信登录",
    "账号密码登录",
    "密码登录",
    "Mobile login",
    "SMS login",
    "Password login",
)
LOGIN_PAGE_PASSWORD_MARKERS = ("password", "passwd", "pwd", "\u5bc6\u7801", "\u53e3\u4ee4")
LOGIN_PAGE_SUBMIT_MARKERS = ("login", "sign in", "log in", "\u767b\u5f55", "\u767b\u9646")
LOGIN_PAGE_ACCOUNT_MARKERS = USERNAME_LABELS + ("请输入手机号", "请输入账号", "请输入用户名")
LOGIN_PAGE_SECURITY_CODE_MARKERS = CAPTCHA_LABELS + SMS_CODE_LABELS + OTP_LABELS + MFA_CODE_LABELS + (
    "请输入验证码",
    "发送验证码",
    "重新发送",
)
SETUP_TRANSIENT_TEXTS = {
    _normalize_text(text)
    for text in (
        "登录",
        "登陆",
        "Login",
        "Sign in",
        "Log in",
        "手机号登录",
        "手机登录",
        "验证码登录",
        "短信登录",
        "账号密码登录",
        "密码登录",
        "发送验证码",
        "重新发送",
        "重新发送(",
        "请选择门户",
        "加载中",
        "Loading",
    )
}


def _is_transient_setup_text(text: str) -> bool:
    return _normalize_text(text) in SETUP_TRANSIENT_TEXTS


def _only_transient_setup_texts(texts: list[str] | tuple[str, ...]) -> bool:
    normalized = [_normalize_text(text) for text in texts if str(text or "").strip()]
    return bool(normalized) and all(text in SETUP_TRANSIENT_TEXTS for text in normalized)


def _text_matches_any_label(text: str, labels: tuple[str, ...]) -> bool:
    normalized = _normalize_text(text)
    return any(normalized == _normalize_text(label) for label in labels)


def _first_ref(
    snapshot_text: str,
    labels: tuple[str, ...],
    *,
    role_markers: tuple[str, ...] = (),
) -> tuple[str, str]:
    normalized_roles = tuple(_normalize_text(item) for item in role_markers)
    candidate_lines: list[tuple[str, str]] = []
    for line in snapshot_text.splitlines():
        normalized_line = _normalize_text(line)
        if normalized_roles and not any(role in normalized_line for role in normalized_roles):
            continue
        ref = _line_ref(line)
        if ref:
            candidate_lines.append((line, ref))

    for line, ref in candidate_lines:
        accessible_name_match = re.search(
            r'^\s*-\s*(?:button|link|tab|menuitem|textbox|combobox|spinbutton|input|textarea)\s+"([^"]+)"',
            line,
            flags=re.I,
        )
        accessible_name = accessible_name_match.group(1) if accessible_name_match else ""
        for label in labels:
            if accessible_name and _normalize_text(label) == _normalize_text(accessible_name):
                return label, ref

    for line, ref in candidate_lines:
        normalized_line = _normalize_text(line)
        for label in labels:
            if _normalize_text(label) in normalized_line:
                return label, ref
    return "", ""


def _field_value(value: str | None, env_name: str | None = None, *, default_env_name: str = "") -> str:
    value_env = env_name_from_placeholder(value)
    if value_env:
        return os.getenv(value_env, "")
    if value is not None and (not env_name or env_name == default_env_name):
        return str(value)
    if env_name:
        return os.getenv(env_name, str(value or ""))
    return str(value or "")


def _optional_field_value(value: str | None, env_name: str | None = None) -> str:
    value_env = env_name_from_placeholder(value)
    if value_env:
        return os.getenv(value_env, "")
    if env_name:
        return os.getenv(env_name, str(value or ""))
    return str(value or "")


def _snapshot_looks_like_login_form(snapshot_text: str) -> bool:
    normalized = _normalize_text(snapshot_text)
    if not normalized:
        return False
    has_post_login_choice = bool(post_login_choice_labels(snapshot_text))
    if has_post_login_choice:
        return False
    has_password = any(_normalize_text(marker) in normalized for marker in LOGIN_PAGE_PASSWORD_MARKERS)
    has_login_submit = any(_normalize_text(marker) in normalized for marker in LOGIN_PAGE_SUBMIT_MARKERS)
    has_account = any(_normalize_text(marker) in normalized for marker in LOGIN_PAGE_ACCOUNT_MARKERS)
    has_security_code = any(_normalize_text(marker) in normalized for marker in LOGIN_PAGE_SECURITY_CODE_MARKERS)
    has_login_mode = any(_normalize_text(marker) in normalized for marker in LOGIN_MODE_TOGGLE_LABELS)
    return bool(
        (has_password and has_login_submit)
        or (has_account and has_security_code and has_login_submit)
        or (has_login_mode and has_login_submit and (has_account or has_security_code or has_password))
    )


def _snapshot_looks_authenticated(snapshot_text: str) -> bool:
    """Recognize durable post-login browser state without site-specific selectors."""

    if not snapshot_text.strip() or _snapshot_looks_like_login_form(snapshot_text):
        return False
    normalized = _normalize_text(snapshot_text)
    has_post_login_choice = bool(post_login_choice_labels(snapshot_text))
    has_navigation_roles = bool(
        re.search(r"(?im)^\s*-\s*(?:menubar|menuitem|navigation)\b", snapshot_text)
    )
    has_post_login_surface = any(
        _normalize_text(marker) in normalized
        for marker in (
            "工作台",
            "应用入口",
            "退出登录",
            "dashboard",
            "workbench",
            "application entry",
            "log out",
            "logout",
        )
    )
    return has_post_login_choice or has_navigation_roles or has_post_login_surface


def _snapshot_has_any_label(snapshot_text: str, labels: tuple[str, ...]) -> bool:
    normalized = _normalize_text(snapshot_text)
    return any(_normalize_text(label) in normalized for label in labels)


def _step_implies_login(step: Any) -> bool:
    if isinstance(step, LoginWithFields):
        return True
    if isinstance(step, (ClickText, ClickMenuItem, ClickSidebarItem, ExpandSidebarGroup)):
        return _snapshot_has_any_label(step.text, LOGIN_BUTTON_LABELS + LOGIN_MODE_TOGGLE_LABELS + ("发送验证码", "重新发送"))
    return False


def _checkpoint_url_candidates(action_plan: Any) -> list[str]:
    candidates: list[str] = []
    for step in getattr(action_plan, "steps", []) or []:
        if isinstance(step, ExpectUrlContains):
            text = str(step.text or "").strip()
            if text and text not in candidates:
                candidates.append(text)
    return candidates


def _usable_checkpoint_texts(values: Any) -> list[str]:
    usable: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = str(value or "").strip()
        normalized = _normalize_text(text)
        if not normalized or normalized in SETUP_TRANSIENT_TEXTS or normalized in seen:
            continue
        seen.add(normalized)
        usable.append(text)
    return usable


def _checkpoint_already_satisfied(
    snapshot_text: str,
    action_plan: Any,
    *,
    allow_login_form: bool = False,
) -> bool:
    if not snapshot_text.strip():
        return False
    if _snapshot_looks_like_login_form(snapshot_text) and not allow_login_form:
        return False
    normalized_snapshot = _normalize_text(snapshot_text)
    checkpoint_results: list[bool] = []
    for step in getattr(action_plan, "steps", []) or []:
        if isinstance(step, ExpectTextVisible):
            texts = _usable_checkpoint_texts([step.text])
            checkpoint_results.append(
                bool(texts) and _normalize_text(texts[0]) in normalized_snapshot
            )
        elif isinstance(step, ExpectAnyTextVisible):
            texts = _usable_checkpoint_texts(step.texts)
            checkpoint_results.append(
                any(_normalize_text(text) in normalized_snapshot for text in texts)
            )
        elif isinstance(step, ExpectPageOrPanelContains):
            texts = _usable_checkpoint_texts(step.texts)
            checkpoint_results.append(
                bool(texts)
                and all(_normalize_text(text) in normalized_snapshot for text in texts)
            )
    return any(checkpoint_results)


def _checkpoint_text_visible_on_login_form(snapshot_text: str, action_plan: Any) -> bool:
    return bool(
        _snapshot_looks_like_login_form(snapshot_text)
        and _checkpoint_already_satisfied(snapshot_text, action_plan, allow_login_form=True)
    )


def _checkpoint_miss_can_continue_from_latest_state(
    snapshot_text: str,
    *,
    login_required: bool,
    login_satisfied: bool,
) -> bool:
    return bool(
        login_required
        and login_satisfied
        and snapshot_text.strip()
        and not _snapshot_looks_like_login_form(snapshot_text)
    )


def _extract_url_from_text(text: str) -> str:
    if not text:
        return ""
    quoted = re.search(r'"url"\s*:\s*"([^"]+)"', text)
    if quoted:
        return quoted.group(1).strip()
    match = re.search(r"https?://[^\s\"'<>),}]+", text)
    return match.group(0).strip() if match else ""


def _url_checkpoint_satisfied(url: str, action_plan: Any) -> bool:
    normalized_url = url.lower()
    if not normalized_url:
        return False
    return any(candidate.lower() in normalized_url for candidate in _checkpoint_url_candidates(action_plan))


def _url_left_login(url: str) -> bool:
    normalized_url = url.lower()
    return bool(normalized_url and "/login" not in normalized_url and "#/login" not in normalized_url)


def _is_reusable_setup_step(step: Any) -> bool:
    return isinstance(
        step,
        (
            ClickText,
            ClickMenuItem,
            ClickSidebarItem,
            ExpandSidebarGroup,
            FillField,
            SelectOption,
            LoginWithFields,
            ExpectTextVisible,
            ExpectAnyTextVisible,
            ExpectPageOrPanelContains,
            ExpectUrlContains,
            PressKey,
        ),
    )


async def _snapshot(mcp: Any, steps: list[str], *, reason: str) -> str:
    tool = _tool_by_name(mcp, "browser_snapshot")
    if tool is None:
        return ""
    snapshot = await _invoke_tool(tool, {})
    text = _snapshot_preview(snapshot)
    steps.append(f"Planner setup captured snapshot for {reason}.")
    return text


async def _wait_for_login_form_snapshot(
    mcp: Any,
    steps: list[str],
    *,
    include_password: bool,
) -> str:
    """Wait for semantic login controls, not a fixed page delay.

    Several SPAs first expose only a splash/logo accessibility tree and mount
    the login form later. A single early snapshot makes valid runtime
    credentials look unavailable. Polling for the required controls is bounded
    and stops as soon as their current MCP refs exist.
    """

    timeout_seconds = _login_form_timeout_seconds()
    latest_snapshot = ""
    for attempt in range(timeout_seconds):
        latest_snapshot = await _snapshot(
            mcp,
            steps,
            reason="wait for semantic login form controls",
        )
        _, username_ref = _first_ref(
            latest_snapshot,
            USERNAME_LABELS,
            role_markers=("textbox", "combobox", "input", "textarea"),
        )
        _, password_ref = _first_ref(
            latest_snapshot,
            PASSWORD_LABELS,
            role_markers=("textbox", "input"),
        )
        if username_ref and (password_ref or not include_password):
            steps.append("Planner setup observed the required semantic login controls.")
            return latest_snapshot
        if attempt < timeout_seconds - 1:
            await _wait_seconds(
                mcp,
                steps,
                1,
                reason="login form controls to mount",
            )
    steps.append(
        "Planner setup login form readiness deadline expired before all required semantic controls appeared."
    )
    return latest_snapshot


async def _current_url(mcp: Any, steps: list[str], *, reason: str) -> str:
    tool = _tool_by_name(mcp, "browser_tabs")
    if tool is not None:
        last_error = ""
        for args in ({"action": "list"}, {}):
            try:
                tabs = await _invoke_tool(tool, args)
                text = safe_json_dumps(tabs, max_length=4000)
                url = _extract_url_from_text(text)
                if url:
                    steps.append(f"Planner setup observed current URL for {reason}: {url}.")
                    return url
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
        if last_error:
            steps.append(f"Planner setup could not inspect browser URL for {reason}: {last_error}")
    return ""


async def _wait_seconds(mcp: Any, steps: list[str], seconds: int, *, reason: str) -> None:
    if seconds <= 0:
        return
    tool = _tool_by_name(mcp, "browser_wait_for")
    if tool is None:
        await asyncio.sleep(seconds)
        steps.append(f"Planner setup waited {seconds} seconds for {reason}.")
        return
    await _invoke_tool(tool, {"time": seconds})
    steps.append(f"Planner setup waited {seconds} seconds for {reason}.")


async def _wait_for_setup_success(mcp: Any, steps: list[str], action_plan: Any, *, reason: str) -> str:
    timeout_seconds = _login_success_timeout_seconds()
    poll_seconds = 2
    attempts = max(1, (timeout_seconds + poll_seconds - 1) // poll_seconds)
    latest_snapshot = ""
    for attempt in range(attempts):
        current_url = await _current_url(mcp, steps, reason=reason)
        if _url_checkpoint_satisfied(current_url, action_plan):
            steps.append("Planner setup observed expected URL checkpoint after login/setup.")
            return latest_snapshot
        if _url_left_login(current_url):
            steps.append("Planner setup observed URL left the login route after login/setup.")
            return latest_snapshot

        latest_snapshot = await _snapshot(mcp, steps, reason=reason)
        if _checkpoint_already_satisfied(latest_snapshot, action_plan):
            steps.append("Planner setup observed expected page checkpoint after login/setup.")
            return latest_snapshot
        if _checkpoint_text_visible_on_login_form(latest_snapshot, action_plan):
            steps.append(
                "Planner setup ignored text checkpoint because the page still looks like a login form."
            )
        if latest_snapshot.strip() and not _snapshot_looks_like_login_form(latest_snapshot):
            steps.append("Planner setup observed page no longer looks like a login form after login/setup.")
            return latest_snapshot

        if attempt < attempts - 1:
            await _wait_seconds(mcp, steps, poll_seconds, reason=reason)
    return latest_snapshot


async def _click_text(
    mcp: Any,
    steps: list[str],
    text: str,
    *,
    snapshot_text: str | None = None,
) -> bool:
    tool = _tool_by_name(mcp, "browser_click")
    if tool is None:
        steps.append(f"Planner setup skipped click_text {text!r}: browser_click is unavailable.")
        return False
    if snapshot_text is None:
        snapshot_text = await _snapshot(mcp, steps, reason=f"click {text!r}")
    args = {"element": text}
    ref = _find_ref(snapshot_text, text)
    if ref:
        args = _tool_target_args(tool, description=text, target=ref)
    elif _snapshot_has_any_label(text, LOGIN_MODE_TOGGLE_LABELS) and (
        _snapshot_looks_like_login_form(snapshot_text)
        or _snapshot_has_any_label(snapshot_text, USERNAME_LABELS + SMS_CODE_LABELS + CAPTCHA_LABELS)
    ):
        steps.append(f"Planner setup skipped login mode click {text!r}: the equivalent login form is already visible.")
        return True
    elif _tool_uses_target_schema(tool):
        steps.append(f"Planner setup could not locate clickable element {text!r} in the latest snapshot.")
        return False
    try:
        await _invoke_tool(tool, args)
    except Exception as exc:
        steps.append(f"Planner setup could not click {text!r}: {type(exc).__name__}: {exc}")
        return False
    steps.append(f"Planner setup clicked {text!r}.")
    return True


async def _type_field(mcp: Any, steps: list[str], label: str, value: str) -> bool:
    tool = _tool_by_name(mcp, "browser_type")
    if tool is None:
        steps.append(f"Planner setup skipped fill_field {label!r}: browser_type is unavailable.")
        return False
    snapshot_text = await _snapshot(mcp, steps, reason=f"fill {label!r}")
    args = {"element": label, "text": value}
    ref = _find_ref(snapshot_text, label)
    if ref:
        args = {**_tool_target_args(tool, description=label, target=ref), "text": value}
    elif _tool_uses_target_schema(tool):
        steps.append(f"Planner setup could not locate field {label!r} in the latest snapshot.")
        return False
    try:
        await _invoke_tool(tool, args)
    except Exception as exc:
        steps.append(f"Planner setup could not fill {label!r}: {type(exc).__name__}: {exc}")
        return False
    steps.append(f"Planner setup filled {label!r}.")
    return True


async def _select_option(mcp: Any, steps: list[str], label: str, option: str) -> bool:
    select_tool = _tool_by_name(mcp, "browser_select_option")
    if select_tool is not None:
        snapshot_text = await _snapshot(mcp, steps, reason=f"select {option!r} from {label!r}")
        args: dict[str, Any] = {"element": label, "values": [option]}
        ref = _find_ref(snapshot_text, label)
        if ref:
            args = {**_tool_target_args(select_tool, description=label, target=ref), "values": [option]}
        elif _tool_uses_target_schema(select_tool):
            steps.append(f"Planner setup could not locate select field {label!r} in the latest snapshot.")
            return False
        try:
            await _invoke_tool(select_tool, args)
        except Exception as exc:
            steps.append(f"Planner setup could not select {option!r} from {label!r}: {type(exc).__name__}: {exc}")
            return False
        steps.append(f"Planner setup selected {option!r} from {label!r}.")
        return True

    steps.append(
        f"Planner setup falling back to click replay for select_option {label!r} -> {option!r}: "
        "browser_select_option is unavailable."
    )
    if not await _click_text(mcp, steps, label):
        return False
    return await _click_text(mcp, steps, option)


async def _type_first_available(
    mcp: Any,
    steps: list[str],
    labels: tuple[str, ...],
    value: str,
    *,
    description: str,
    required: bool = False,
    snapshot_text: str = "",
) -> bool:
    if not value:
        if required:
            steps.append(f"Planner setup could not fill {description}: configured value is empty.")
        return False
    tool = _tool_by_name(mcp, "browser_type")
    if tool is None:
        steps.append(f"Planner setup skipped {description}: browser_type is unavailable.")
        return False

    snapshot_text = snapshot_text or await _snapshot(mcp, steps, reason=f"fill {description}")
    label, ref = _first_ref(
        snapshot_text,
        labels,
        role_markers=("textbox", "combobox", "spinbutton", "input", "textarea"),
    )
    if ref:
        await _invoke_tool(
            tool,
            {**_tool_target_args(tool, description=label, target=ref), "text": value},
        )
        steps.append(f"Planner setup filled {description}.")
        return True

    last_error = ""
    if _tool_uses_target_schema(tool):
        if required:
            steps.append(f"Planner setup could not locate {description} in the latest snapshot.")
        else:
            steps.append(f"Planner setup did not find optional {description}; continuing.")
        return False
    for label in labels:
        try:
            args = {"element": label, "text": value}
            if _tool_uses_target_schema(tool):
                args = {**_tool_target_args(tool, description=label, target=label), "text": value}
            await _invoke_tool(tool, args)
            steps.append(f"Planner setup filled {description}.")
            return True
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
    if required:
        steps.append(f"Planner setup could not locate {description}; last error: {last_error or 'no matching field'}.")
    else:
        steps.append(f"Planner setup did not find optional {description}; continuing.")
    return False


async def _click_first_available(
    mcp: Any,
    steps: list[str],
    labels: tuple[str, ...],
    *,
    description: str,
) -> bool:
    tool = _tool_by_name(mcp, "browser_click")
    if tool is None:
        steps.append(f"Planner setup skipped {description}: browser_click is unavailable.")
        return False

    snapshot_text = await _snapshot(mcp, steps, reason=f"click {description}")
    label, ref = _first_ref(
        snapshot_text,
        labels,
        role_markers=("button", "link", "tab", "menuitem"),
    )
    if ref:
        await _invoke_tool(tool, _tool_target_args(tool, description=label, target=ref))
        steps.append(f"Planner setup clicked {description}.")
        return True

    last_error = ""
    if _tool_uses_target_schema(tool):
        steps.append(f"Planner setup could not locate {description} in the latest snapshot.")
        return False
    for label in labels:
        try:
            args = {"element": label}
            if _tool_uses_target_schema(tool):
                args = _tool_target_args(tool, description=label, target=label)
            await _invoke_tool(tool, args)
            steps.append(f"Planner setup clicked {description}.")
            return True
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
    steps.append(f"Planner setup could not locate {description}; last error: {last_error or 'no matching button'}.")
    return False


async def _login_with_fields(
    mcp: Any,
    steps: list[str],
    step: LoginWithFields,
    action_plan: Any,
) -> tuple[bool, bool, bool]:
    username = _field_value(step.username, step.username_env, default_env_name="TEST_USERNAME")
    uses_security_code_login = bool(
        step.sms_code
        or step.sms_code_env
        or step.otp
        or step.otp_env
        or step.mfa_code
        or step.mfa_code_env
    )
    include_password = bool(step.password) or step.password_env != "TEST_PASSWORD" or not uses_security_code_login
    password = _field_value(step.password, step.password_env, default_env_name="TEST_PASSWORD") if include_password else ""
    captcha = _optional_field_value(step.captcha, step.captcha_env or env_name_from_placeholder(step.captcha))
    sms_code = _optional_field_value(step.sms_code, step.sms_code_env or env_name_from_placeholder(step.sms_code))
    otp = _optional_field_value(step.otp, step.otp_env or env_name_from_placeholder(step.otp))
    mfa_code = _optional_field_value(step.mfa_code, step.mfa_code_env or env_name_from_placeholder(step.mfa_code))

    current_snapshot = await _snapshot(
        mcp,
        steps,
        reason="detect an already authenticated setup state",
    )
    current_url = await _current_url(
        mcp,
        steps,
        reason="detect an already authenticated setup state",
    )
    if _snapshot_looks_authenticated(current_snapshot) and (
        _url_left_login(current_url) or not current_url
    ):
        steps.append(
            "Planner setup observed a durable authenticated surface; login_with_fields is already satisfied."
        )
        return True, False, False

    login_form_snapshot = await _wait_for_login_form_snapshot(
        mcp,
        steps,
        include_password=include_password,
    )

    did_anything = False
    username_filled = await _type_first_available(
        mcp,
        steps,
        USERNAME_LABELS,
        username,
        description="login username/account field",
        required=True,
        snapshot_text=login_form_snapshot,
    )
    did_anything = username_filled or did_anything
    password_filled = True
    if include_password:
        password_filled = await _type_first_available(
            mcp,
            steps,
            PASSWORD_LABELS,
            password,
            description="login password field",
            required=True,
            snapshot_text=login_form_snapshot,
        )
        did_anything = password_filled or did_anything
    for labels, value, description in (
        (CAPTCHA_LABELS, captcha, "login captcha/security code field"),
        (SMS_CODE_LABELS, sms_code, "login SMS/mobile verification code field"),
        (OTP_LABELS, otp, "login OTP field"),
        (MFA_CODE_LABELS, mfa_code, "login MFA code field"),
    ):
        did_anything = (
            await _type_first_available(
                mcp,
                steps,
                labels,
                value,
                description=description,
                required=False,
                snapshot_text=login_form_snapshot,
            )
            or did_anything
        )
    submitted = False
    if username_filled and password_filled:
        submitted = await _click_first_available(mcp, steps, LOGIN_BUTTON_LABELS, description="login submit button")
        did_anything = submitted or did_anything
    else:
        steps.append("Planner setup left login submit untouched because required login fields were not ready.")
    if submitted:
        await _wait_for_setup_success(mcp, steps, action_plan, reason="login transition")
        steps.append("Planner setup replayed login_with_fields before LLM exploration.")
        return True, True, True
    if did_anything:
        steps.append("Planner setup partially filled login_with_fields but did not submit it.")
    return False, False, did_anything


async def _wait_for_text(mcp: Any, steps: list[str], text: str) -> bool:
    tool = _tool_by_name(mcp, "browser_wait_for")
    if tool is not None:
        try:
            await _invoke_tool(tool, {"text": text})
        except Exception as exc:
            steps.append(f"Planner setup could not wait for text {text!r}: {type(exc).__name__}: {exc}")
            return False
        steps.append(f"Planner setup waited for text {text!r}.")
        return True
    snapshot_text = await _snapshot(mcp, steps, reason=f"verify {text!r}")
    if _normalize_text(text) in _normalize_text(snapshot_text):
        steps.append(f"Planner setup observed text {text!r}.")
        return True
    else:
        steps.append(f"Planner setup could not verify text {text!r}; Planner Explorer will continue from the latest page state.")
        return False


async def _wait_for_url_contains(mcp: Any, steps: list[str], action_plan: Any, text: str) -> bool:
    current_url = await _current_url(mcp, steps, reason=f"verify URL contains {text!r}")
    if text.lower() in current_url.lower():
        steps.append(f"Planner setup observed URL containing {text!r}.")
        return True

    snapshot_text = await _wait_for_setup_success(mcp, steps, action_plan, reason=f"URL checkpoint {text!r}")
    current_url = await _current_url(mcp, steps, reason=f"verify URL contains {text!r}")
    if text.lower() in current_url.lower() or text.lower() in _extract_url_from_text(snapshot_text).lower():
        steps.append(f"Planner setup observed URL containing {text!r}.")
        return True
    steps.append(f"Planner setup could not verify URL contains {text!r}; Planner Explorer will continue from the latest page state.")
    return False


async def _soft_check_transient_texts(mcp: Any, steps: list[str], texts: list[str], *, reason: str) -> None:
    snapshot_text = await _snapshot(mcp, steps, reason=reason)
    normalized_snapshot = _normalize_text(snapshot_text)
    matched = next((text for text in texts if _normalize_text(text) in normalized_snapshot), "")
    if matched:
        steps.append(f"Planner setup observed transient checkpoint {matched!r}.")
    else:
        joined = ", ".join(repr(text) for text in texts)
        steps.append(f"Planner setup treated transient checkpoint(s) {joined} as soft; continuing replay.")


async def execute_planner_setup_action_dsl(mcp: Any, setup_action_dsl: str) -> PlannerSetupResult:
    """Execute reusable setup DSL in the Planner MCP browser before LLM exploration.

    This intentionally supports the stable navigation/login subset explicitly
    supplied by the platform as setup DSL. Case-specific terminal actions remain
    Planner/Generator work.
    """

    if not setup_action_dsl.strip():
        return PlannerSetupResult()

    steps: list[str] = []
    try:
        action_plan = parse_action_plan_json(setup_action_dsl)
    except ValueError as exc:
        return PlannerSetupResult(
            steps=[f"Planner setup skipped: setup Action DSL could not be parsed: {exc}"],
            setup_blocked=True,
            warning=str(exc),
        )

    executed = False
    login_required = any(_step_implies_login(step) for step in action_plan.steps)
    login_submitted = False
    login_satisfied = not login_required
    setup_blocked = False
    warning = ""
    if not any(_is_reusable_setup_step(step) for step in action_plan.steps):
        for step in action_plan.steps:
            steps.append(
                f"Planner setup left {step.action!r} for Planner/Generator because it is not a reusable setup navigation action."
            )
        return PlannerSetupResult(steps=[redact_sensitive_text(step) for step in steps])
    initial_snapshot = await _snapshot(mcp, steps, reason="pre-setup checkpoint")
    if _checkpoint_already_satisfied(initial_snapshot, action_plan):
        steps.append("Planner setup skipped replay because the supplied prerequisite checkpoint is already visible.")
        return PlannerSetupResult(
            steps=[redact_sensitive_text(step) for step in steps],
            snapshot_text=initial_snapshot,
            executed=False,
            login_required=login_required,
            login_submitted=False,
            post_setup_still_login=False,
            setup_blocked=False,
            warning="",
        )

    for step in action_plan.steps:
        if isinstance(step, (ClickText, ClickMenuItem, ClickSidebarItem, ExpandSidebarGroup)):
            click_snapshot = await _snapshot(mcp, steps, reason=f"click {step.text!r}")
            visible_post_login_choices = {
                _normalize_text(label) for label in post_login_choice_labels(click_snapshot)
            }
            clicked = await _click_text(mcp, steps, step.text, snapshot_text=click_snapshot)
            if not clicked:
                setup_blocked = True
                warning = f"当前页面中没有找到可点击的“{step.text}”，请确认登录后的页面是否已加载完成。"
                break
            if _text_matches_any_label(step.text, LOGIN_BUTTON_LABELS):
                login_submitted = True
                await _wait_for_setup_success(mcp, steps, action_plan, reason="login transition")
                login_satisfied = True
            elif _normalize_text(step.text) in visible_post_login_choices:
                await _wait_for_setup_success(
                    mcp,
                    steps,
                    action_plan,
                    reason="post-login choice transition",
                )
            executed = True
        elif isinstance(step, FillField):
            filled = await _type_field(mcp, steps, step.label, _field_value(step.value, step.value_env))
            if not filled:
                setup_blocked = True
                warning = f"Planner setup could not replay fill_field {step.label!r}."
                break
            executed = True
        elif isinstance(step, Search):
            searched = await _type_field(mcp, steps, step.label, step.value)
            if not searched:
                setup_blocked = True
                warning = f"Planner setup could not replay search {step.label!r}."
                break
            snapshot_text = await _snapshot(mcp, steps, reason=f"search {step.value!r}")
            if step.value not in snapshot_text:
                press_tool = _tool_by_name(mcp, "browser_press_key")
                if press_tool is not None:
                    try:
                        await _invoke_tool(press_tool, {"key": "Enter"})
                        steps.append("Planner setup submitted the search with Enter because no type-ahead result was observed.")
                    except Exception as exc:
                        steps.append(f"Planner setup could not submit search with Enter: {type(exc).__name__}: {exc}")
            executed = True
        elif isinstance(step, SelectOption):
            selected = await _select_option(mcp, steps, step.label, step.option)
            if not selected:
                setup_blocked = True
                warning = f"Planner setup could not replay select_option {step.label!r} -> {step.option!r}."
                break
            executed = True
        elif isinstance(step, LoginWithFields):
            step_login_satisfied, step_login_submitted, step_login_acted = await _login_with_fields(
                mcp,
                steps,
                step,
                action_plan,
            )
            login_satisfied = step_login_satisfied or login_satisfied
            login_submitted = step_login_submitted or login_submitted
            executed = step_login_acted or executed
            if not step_login_satisfied:
                setup_blocked = True
                warning = "Planner setup did not submit login_with_fields; required login fields or submit button were not ready."
                break
        elif isinstance(step, ExpectTextVisible):
            if _is_transient_setup_text(step.text):
                await _soft_check_transient_texts(
                    mcp,
                    steps,
                    [step.text],
                    reason=f"soft transient checkpoint {step.text!r}",
                )
                continue
            if not await _wait_for_text(mcp, steps, step.text):
                latest_snapshot = await _snapshot(mcp, steps, reason=f"checkpoint after missing text {step.text!r}")
                if _checkpoint_already_satisfied(latest_snapshot, action_plan):
                    steps.append("Planner setup stopped replay because the supplied prerequisite checkpoint is already visible.")
                    break
                if _checkpoint_miss_can_continue_from_latest_state(
                    latest_snapshot,
                    login_required=login_required,
                    login_satisfied=login_satisfied,
                ):
                    warning = (
                        f"Planner setup could not verify text {step.text!r}; "
                        "Planner Explorer will continue from the latest authenticated page state."
                    )
                    steps.append("Planner setup treated the missing text checkpoint as soft after login succeeded.")
                    break
                setup_blocked = True
                warning = f"Planner setup could not verify text {step.text!r}."
                break
        elif isinstance(step, ExpectAnyTextVisible):
            if _only_transient_setup_texts(tuple(step.texts)):
                await _soft_check_transient_texts(
                    mcp,
                    steps,
                    [str(candidate) for candidate in step.texts],
                    reason="soft transient any-text checkpoint",
                )
                continue
            matched = False
            for candidate in step.texts:
                try:
                    if await _wait_for_text(mcp, steps, candidate):
                        matched = True
                        break
                except Exception as exc:
                    steps.append(f"Planner setup could not verify candidate text {candidate!r}: {type(exc).__name__}: {exc}")
                    break
            if not matched:
                latest_snapshot = await _snapshot(mcp, steps, reason="checkpoint after missing any-text assertion")
                if _checkpoint_already_satisfied(latest_snapshot, action_plan):
                    steps.append("Planner setup stopped replay because the supplied prerequisite checkpoint is already visible.")
                    break
                if _checkpoint_miss_can_continue_from_latest_state(
                    latest_snapshot,
                    login_required=login_required,
                    login_satisfied=login_satisfied,
                ):
                    warning = (
                        "Planner setup could not verify any expected text from expect_any_text_visible; "
                        "Planner Explorer will continue from the latest authenticated page state."
                    )
                    steps.append("Planner setup treated the missing any-text checkpoint as soft after login succeeded.")
                    break
                setup_blocked = True
                warning = "Planner setup could not verify any expected text from expect_any_text_visible."
                break
        elif isinstance(step, ExpectPageOrPanelContains):
            latest_snapshot = await _snapshot(
                mcp,
                steps,
                reason="verify page/panel checkpoint",
            )
            normalized_snapshot = _normalize_text(latest_snapshot)
            required_texts = _usable_checkpoint_texts(step.texts)
            if required_texts and all(
                _normalize_text(candidate) in normalized_snapshot for candidate in required_texts
            ):
                steps.append("Planner setup observed the required page/panel text checkpoint.")
                continue
            if _checkpoint_already_satisfied(latest_snapshot, action_plan):
                steps.append("Planner setup stopped replay because another supplied checkpoint is already visible.")
                break
            if _checkpoint_miss_can_continue_from_latest_state(
                latest_snapshot,
                login_required=login_required,
                login_satisfied=login_satisfied,
            ):
                warning = (
                    "Planner setup could not verify the page/panel checkpoint; "
                    "Planner Explorer will continue from the latest authenticated page state."
                )
                steps.append("Planner setup treated the missing page/panel checkpoint as soft after login succeeded.")
                break
            setup_blocked = True
            warning = "Planner setup could not verify the required page/panel text checkpoint."
            break
        elif isinstance(step, ExpectUrlContains):
            if not await _wait_for_url_contains(mcp, steps, action_plan, step.text):
                latest_snapshot = await _snapshot(mcp, steps, reason=f"checkpoint after missing URL {step.text!r}")
                if _checkpoint_already_satisfied(latest_snapshot, action_plan):
                    steps.append("Planner setup stopped replay because the supplied prerequisite checkpoint is already visible.")
                    break
                if _checkpoint_text_visible_on_login_form(latest_snapshot, action_plan):
                    steps.append(
                        "Planner setup ignored text checkpoint after missing URL because the page still looks like a login form."
                    )
                if _checkpoint_miss_can_continue_from_latest_state(
                    latest_snapshot,
                    login_required=login_required,
                    login_satisfied=login_satisfied,
                ):
                    warning = (
                        f"Planner setup could not verify URL contains {step.text!r}; "
                        "Planner Explorer will continue from the latest authenticated page state."
                    )
                    steps.append("Planner setup treated the missing URL checkpoint as soft after login succeeded.")
                    break
                setup_blocked = True
                warning = f"Planner setup could not verify URL contains {step.text!r}."
                break
        elif isinstance(step, PressKey):
            tool = _tool_by_name(mcp, "browser_press_key") or _tool_by_name(mcp, "browser_keyboard_press")
            if tool is None:
                steps.append(f"Planner setup skipped press_key {step.key!r}: key press tool is unavailable.")
                continue
            try:
                await _invoke_tool(tool, {"key": step.key})
            except Exception as exc:
                setup_blocked = True
                warning = f"Planner setup could not press key {step.key!r}: {type(exc).__name__}: {exc}"
                steps.append(warning)
                break
            steps.append(f"Planner setup pressed key {step.key!r}.")
            executed = True
        else:
            steps.append(
                f"Planner setup left {step.action!r} for Planner/Generator because it is not a reusable setup navigation action."
            )

    snapshot_text = await _snapshot(mcp, steps, reason="post-setup checkpoint") if executed else ""
    current_url = await _current_url(mcp, steps, reason="post-setup checkpoint") if executed else ""
    setup_checkpoint_satisfied = bool(
        _checkpoint_already_satisfied(snapshot_text, action_plan)
        or _url_checkpoint_satisfied(current_url, action_plan)
        or _url_left_login(current_url)
    )
    post_setup_still_login = bool(
        login_required
        and executed
        and _snapshot_looks_like_login_form(snapshot_text)
        and not setup_checkpoint_satisfied
    )
    if not warning and login_required and not login_satisfied and executed:
        warning = "Planner setup did not submit login_with_fields; required login fields or submit button were not ready."
        setup_blocked = True
    elif not warning and post_setup_still_login:
        if "加载失败" in snapshot_text:
            warning = "登录页显示“加载失败”，提交登录后仍未进入系统，请检查该测试环境页面是否可以正常加载。"
        else:
            warning = "登录信息已提交，但页面仍停留在登录界面，请检查账号、验证码或登录后的页面跳转。"
        setup_blocked = True
    if warning:
        steps.append(warning)
    if executed:
        steps.append("Planner setup replayed verified setup Action DSL before LLM exploration.")
    return PlannerSetupResult(
        steps=[redact_sensitive_text(step) for step in steps],
        snapshot_text=snapshot_text,
        executed=executed,
        login_required=login_required,
        login_submitted=login_submitted,
        post_setup_still_login=post_setup_still_login,
        setup_blocked=setup_blocked,
        warning=warning,
    )
