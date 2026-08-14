"""Deterministic Playwright Test runner.

This module intentionally does not use LLMs or MCP. It only executes a generated
helper-based Playwright Test file and reports the real Playwright exit code.
"""

from __future__ import annotations

import atexit
import signal
import ctypes
import json
from ctypes import wintypes
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment

from .action_models import FillField, LoginWithFields
from .action_schema import parse_action_plan_json
from .env_vars import credential_env_name_for_field, env_name_from_placeholder
from .generator_risk import analyze_generated_code, format_blocking_risk_error
from .mcp_client import resolve_npx_command
from .paths import PROJECT_ROOT, RUNTIME_ROOT
from .browser_policy import effective_browser_headless, force_headed_enabled
from .blocking_conditions import blocking_condition_summary_zh, extract_unexpected_blocking_conditions
from .safety import is_truthy, redact_sensitive_text
from .runner_diagnostics import (
    ACTIVE_PAGE_CONTEXT_PREFIX,
    classify_runner_failure,
    diagnostics_as_step_lines,
)
from .schemas import AgentRunReport, RunnerFailureDiagnostic, RunnerResult


GENERATED_TEST_DIR = RUNTIME_ROOT / "tests" / "generated"
RUNTIME_HELPERS_DIR = RUNTIME_ROOT / "tests" / "helpers"
SOURCE_HELPERS_DIR = PROJECT_ROOT / "tests" / "helpers"
TEST_RESULTS_DIR = RUNTIME_ROOT / "test-results"
PLAYWRIGHT_CONFIG = PROJECT_ROOT / "playwright.config.ts"
DEFAULT_STORAGE_STATE = PROJECT_ROOT / "playwright" / ".auth" / "user.json"
DEFAULT_RUNNER_TIMEOUT_SECONDS = 300
MAX_REPORT_SCREENSHOTS = 12
PAGE_WARNING_PREFIX = "[AGENT_PAGE_WARNING]"
PRINT_INTERCEPT_PREFIX = "[AGENT_PRINT_INTERCEPT]"
_HELPER_SYNC_LOCK = threading.Lock()


def _effective_runner_print_mode(env: dict[str, str]) -> str:
    """Resolve the print policy once for the Python runner and its Node child.

    The generated Playwright helpers read the environment independently from
    this process.  Returning a normalized value here and writing it back to
    ``env`` prevents the report from claiming one policy while the child
    process executes another (this happened when a long-lived Agent retained
    an older ``cancel`` value).
    """

    configured = str(env.get("RUNNER_PRINT_MODE") or "").strip().lower()
    if configured in {"intercept", "cancel", "real"}:
        return configured
    # Keep the legacy switches backwards compatible.  They are only consulted
    # when the explicit three-way setting is absent or invalid.
    if is_truthy(env.get("RUNNER_REAL_PRINT")):
        return "cancel"
    legacy_intercept = str(env.get("RUNNER_INTERCEPT_PRINT") or "")
    if re.fullmatch(r"(?:0|false|no|off)", legacy_intercept, re.IGNORECASE):
        return "cancel"
    # Safe unattended default: never open the browser/OS print preview.
    return "intercept"


def _extract_print_interception_events(*texts: str) -> list[str]:
    events: list[str] = []
    for text in texts:
        for line in str(text or "").splitlines():
            if PRINT_INTERCEPT_PREFIX in line:
                cleaned = line.strip()
                if cleaned and cleaned not in events:
                    events.append(cleaned)
    return events


class RunnerCancelledError(RuntimeError):
    """Raised after the active Playwright process tree has been terminated."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


_ACTIVE_PROCESS_LOCK = threading.Lock()
class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_WINDOWS_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_WINDOWS_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_WINDOWS_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None


def _create_windows_kill_job() -> int | None:
    if _WINDOWS_KERNEL32 is None:
        return None
    _WINDOWS_KERNEL32.CreateJobObjectW.restype = wintypes.HANDLE
    _WINDOWS_KERNEL32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _WINDOWS_KERNEL32.SetInformationJobObject.restype = wintypes.BOOL
    _WINDOWS_KERNEL32.AssignProcessToJobObject.restype = wintypes.BOOL
    _WINDOWS_KERNEL32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _WINDOWS_KERNEL32.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
    ]
    _WINDOWS_KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _WINDOWS_KERNEL32.CloseHandle.restype = wintypes.BOOL
    handle = _WINDOWS_KERNEL32.CreateJobObjectW(None, None)
    if not handle:
        return None
    info = _JobObjectExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = _WINDOWS_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    configured = _WINDOWS_KERNEL32.SetInformationJobObject(
        handle,
        _WINDOWS_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not configured:
        _WINDOWS_KERNEL32.CloseHandle(handle)
        return None
    return int(handle)


_WINDOWS_KILL_JOB = _create_windows_kill_job()


def _assign_process_to_windows_kill_job(process: subprocess.Popen[str]) -> None:
    if _WINDOWS_KERNEL32 is None or _WINDOWS_KILL_JOB is None:
        return
    process_handle = getattr(process, "_handle", None)
    if process_handle is None:
        return
    try:
        _WINDOWS_KERNEL32.AssignProcessToJobObject(
            wintypes.HANDLE(_WINDOWS_KILL_JOB),
            wintypes.HANDLE(int(process_handle)),
        )
    except (OSError, TypeError, ValueError):
        pass

_ACTIVE_PROCESSES: set[subprocess.Popen[str]] = set()


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def _terminate_all_active_processes() -> None:
    with _ACTIVE_PROCESS_LOCK:
        processes = list(_ACTIVE_PROCESSES)
    for process in processes:
        _terminate_process_tree(process)


atexit.register(_terminate_all_active_processes)


def _run_cancellable_subprocess(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    popen_kwargs: dict[str, object] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    process = subprocess.Popen(command, **popen_kwargs)  # type: ignore[arg-type]
    if os.name == "nt":
        _assign_process_to_windows_kill_job(process)
    with _ACTIVE_PROCESS_LOCK:
        _ACTIVE_PROCESSES.add(process)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_tree(process)
                stdout, stderr = process.communicate()
                raise RunnerCancelledError(
                    "Runner cancelled by request.",
                    stdout=stdout or "",
                    stderr=stderr or "",
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_tree(process)
                stdout, stderr = process.communicate()
                raise subprocess.TimeoutExpired(
                    command,
                    timeout,
                    output=stdout or "",
                    stderr=stderr or "",
                )
            try:
                stdout, stderr = process.communicate(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                continue
            return subprocess.CompletedProcess(
                command,
                process.returncode or 0,
                stdout or "",
                stderr or "",
            )
    finally:
        with _ACTIVE_PROCESS_LOCK:
            _ACTIVE_PROCESSES.discard(process)

FORBIDDEN_CODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bchild_process\b|from\s+['\"]node:child_process['\"]|from\s+['\"]child_process['\"]"), "child_process is not allowed."),
    (re.compile(r"\brequire\s*\("), "CommonJS require is not allowed in generated tests."),
    (re.compile(r"\bexec(?:File)?\s*\(|\bspawn\s*\("), "Process execution is not allowed."),
    (re.compile(r"\beval\s*\(|\bFunction\s*\("), "Dynamic code execution is not allowed."),
    (re.compile(r"\bpage\.evaluate\s*\(|\.evaluate\s*\("), "Browser-side evaluate is not allowed."),
    (re.compile(r"\baddInitScript\s*\("), "Browser-side init scripts are not allowed."),
    (re.compile(r"\bsetInputFiles\s*\(|\bupload\b|\bdownload\b", flags=re.I), "Uploads and downloads are not allowed."),
    (re.compile(r"\bfetch\s*\(|\bXMLHttpRequest\b"), "Generated tests should not make direct HTTP calls."),
)

HELPER_IMPORT_PATTERN = re.compile(r"from\s+['\"]\.\./helpers['\"]")
PLAYWRIGHT_TEST_CALL_PATTERN = re.compile(r"\btest(?:\.(?:only|skip|fixme))?\s*\(")
FAILURE_LINE_PATTERN = re.compile(
    r"^\s*(SyntaxError|Error|TimeoutError|TypeError|ReferenceError):\s+(.+)$",
    flags=re.M,
)
TARGET_HTTP_FAILURES: tuple[tuple[str, int, str, str, str, str], ...] = (
    (
        "504 gateway timeout",
        504,
        "504 Gateway Timeout",
        "目标网关等待后端业务服务响应超时，测试尚未进入登录或业务页面。",
        "这是目标环境或上游服务故障，不是 Playwright 脚本、账号密码或验证码错误。",
        "请先恢复后端服务或网关链路；如果环境地址近期变更，同时检查 Goal URL 后重试。",
    ),
    (
        "503 service unavailable",
        503,
        "503 Service Unavailable",
        "目标服务当前不可用，可能尚未启动、正在维护或处于过载状态，测试尚未进入业务页面。",
        "这是目标环境故障，不是 Playwright 脚本、账号密码或验证码错误。",
        "请先恢复目标服务后重试。",
    ),
    (
        "502 bad gateway",
        502,
        "502 Bad Gateway",
        "目标网关未能从后端业务服务获得正常响应，测试尚未进入登录或业务页面。",
        "这是目标环境故障，不是 Playwright 脚本、账号密码或验证码错误。",
        "请先恢复目标环境；如果环境地址近期变更，同时检查 Goal URL 后重试。",
    ),
    (
        "500 internal server error",
        500,
        "500 Internal Server Error",
        "目标应用在处理请求时发生内部异常，测试尚未进入可验证的业务页面。",
        "这是目标应用服务端错误，通常不是账号密码或验证码错误。",
        "请先查看目标应用服务端日志并恢复接口或页面后重试。",
    ),
    (
        "404 not found",
        404,
        "404 Not Found",
        "Goal URL 指向的页面或路由不存在，或者当前部署地址与测试配置不一致。",
        "测试尚未进入登录或业务页面，应优先检查目标地址和部署配置。",
        "请确认 Goal URL、环境 Base URL 和部署路由后重试。",
    ),
)
EMAIL_PATTERN = re.compile(r"(?<![A-Z0-9._%+-])([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})(?![A-Z0-9.-])", flags=re.I)
USERNAME_PATTERNS = (
    re.compile(r"(?:账号|账户|用户名|用户|邮箱|邮箱账号)\s*[:：=]\s*([^\s,，;；。]+)", flags=re.I),
    re.compile(r"\b(?:username|user|account|email|mail)\s*[:：=]\s*([^\s,，;；。]+)", flags=re.I),
)
PASSWORD_PATTERNS = (
    re.compile(r"(?:密码|口令)\s*[:：=]\s*([^\s,，;；。]+)", flags=re.I),
    re.compile(r"(?:密码|口令)\s*([A-Za-z0-9!@#$%^&*._~+-]+)", flags=re.I),
    re.compile(r"\b(?:password|passwd|pwd)\s*[:：=]\s*([^\s,，;；。]+)", flags=re.I),
)

CAPTCHA_ENV_LITERAL_PATTERN = re.compile(
    r"(?P<prefix>\bcaptcha\s*:\s*)"
    r"(?P<quote>[\"'`])"
    r"(?P<token>(?:\$\{\s*)?(?:process\.env\.)?[A-Z][A-Z0-9_]{2,}(?:\s*\})?)"
    r"(?P=quote)"
    r"(?P<suffix>\s*,?)"
)
PHONE_PATTERN = re.compile(
    r"(?:手机号(?:码)?|手机|mobile|phone)\s*(?:登录)?\s*[:：=]?\s*[`\"'“”]?"
    r"(?P<value>1[3-9]\d{9})",
    flags=re.I,
)
SECURITY_CODE_PATTERNS = (
    re.compile(
        r"(?:短信验证码|短信码|sms\s*code|verification\s*code|验证码|校验码)"
        r"\s*[:：=]?\s*[`\"'“”]?(?P<value>[A-Za-z0-9]{1,12})",
        flags=re.I,
    ),
    re.compile(
        r"(?:otp|mfa|2fa|动态口令|安全码)\s*[:：=]?\s*[`\"'“”]?"
        r"(?P<value>[A-Za-z0-9]{1,12})",
        flags=re.I,
    ),
)
LEGACY_DETAIL_PANEL_ASSERTION_PATTERN = re.compile(
    r"""
    \s*//[^\n]*(?:详情|detail)[^\n]*\n
    \s*const\s+detailPanel\s*=\s*activePage\s*
    \.locator\(\s*["'`](?P<selector>.*?(?:el-dialog|el-drawer|role\s*=\s*['"]?dialog).*?)["'`]\s*\)
    \s*\.last\(\);\s*
    await\s+expect\(detailPanel\)\.toBeVisible\(\s*\{\s*timeout:\s*\d+\s*\}\s*\);\s*
    await\s+expect\(detailPanel\)\.toContainText\(\s*(?P<first>/[^/\n]+/[a-z]*)\s*,\s*\{\s*timeout:\s*\d+\s*,?\s*\}\s*\);\s*
    await\s+expect\(detailPanel\)\.toContainText\(\s*(?P<second>/[^/\n]+/[a-z]*)\s*,\s*\{\s*timeout:\s*\d+\s*,?\s*\}\s*\);
    """,
    flags=re.S | re.X | re.I,
)
LEGACY_PRINT_EVALUATE_BLOCK_PATTERN = re.compile(
    r"""
    (?P<indent>^[ \t]*)
    (?:/\*.*?(?:print|打印|出票).*?\*/\s*)?
    const\s+appPage\s*=\s*activePage;\s*
    const\s+browserContext\s*=\s*activePage\.context\(\);\s*
    await\s+browserContext\.addInitScript\(\s*\(\)\s*=>\s*\{.*?Object\.defineProperty\(\s*window\s*,\s*["']print["'].*?\}\s*\);\s*
    await\s+activePage\.evaluate\(\s*\(\)\s*=>\s*\{.*?Object\.defineProperty\(\s*window\s*,\s*["']print["'].*?\}\s*\);\s*
    const\s+pagesBeforePrinting\s*=\s*new\s+Set\(\s*browserContext\.pages\(\)\s*\);\s*
    const\s+(?P<button>[A-Za-z_$][\w$]*)\s*=\s*activePage\s*
    \.getByRole\(\s*["']button["']\s*,\s*\{\s*name\s*:\s*/出票并打印/[a-z]*\s*\}\s*\)
    .*?\.first\(\);\s*
    await\s+expect\(\s*(?P=button)\s*\)\.toBeVisible\(\s*\{\s*timeout\s*:\s*[\d_]+\s*\}\s*\);\s*
    await\s+(?P=button)\.click\(\);\s*
    await\s+activePage\.waitForTimeout\(\s*[\d_]+\s*\);\s*
    (?:/\*.*?\*/\s*)?
    for\s*\(\s*const\s+openedPage\s+of\s+browserContext\.pages\(\)\s*\)\s*\{.*?\n(?P=indent)\}\s*
    activePage\s*=\s*appPage\s*;
    """,
    flags=re.S | re.M | re.X,
)
LEGACY_TEXT_CLICK_HELPER_PATTERN = re.compile(r"\bclickVisibleTextMaybeSwitchPage\s*\(")
DIRECT_PLACEHOLDER_STRING_LOCATOR_PATTERN = re.compile(
    r"(?P<scope>\b[A-Za-z_$][\w$]*)\.getByPlaceholder\("
    r"(?P<literal>'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")"
    r"(?P<options>\s*,\s*\{[^{}]*\})?\)"
    r"(?!\s*\.(?:and|first|nth|locator|filter|or)\b)"
)
CAPTCHA_MFA_BLOCKER_PATTERN = re.compile(
    r"(?:\bcaptcha[_\s-]*mfa\b[\s\S]{0,160}\bblocker\b|"
    r"\btype\s*:\s*['\"]captcha_mfa['\"])",
    flags=re.I,
)
LEGACY_TARGET_HTTP_GUARD_PATTERN = re.compile(
    r"await\s+expect\(\s*activePage\.locator\(\s*['\"]body['\"]\s*\)\s*\)"
    r"\.not\.toContainText\(\s*/502 Bad Gateway\|503 Service Unavailable\|504 Gateway Timeout\|"
    r"500 Internal Server Error\|404 Not Found/i\s*,\s*\{\s*timeout:\s*\d+\s*\}\s*,?\s*\);?",
    flags=re.S,
)


def normalize_generated_code_for_runner(code: str) -> str:
    """Normalize safe legacy generated-code patterns before execution."""

    def replace_captcha_env_literal(match: re.Match[str]) -> str:
        env_name = env_name_from_placeholder(match.group("token"))
        if not env_name:
            return match.group(0)
        return f"{match.group('prefix')}process.env.{env_name} || ''{match.group('suffix')}"

    normalized = CAPTCHA_ENV_LITERAL_PATTERN.sub(replace_captcha_env_literal, code)
    normalized = _normalize_legacy_detail_panel_assertions(normalized)
    normalized = _normalize_legacy_print_evaluate_blocks(normalized)
    normalized = _normalize_legacy_text_click_helper(normalized)
    normalized = _normalize_ambiguous_placeholder_locators(normalized)
    normalized = _normalize_non_blocking_page_warning_guard(normalized)
    return normalized

def _normalize_non_blocking_page_warning_guard(code: str) -> str:
    normalized = LEGACY_TARGET_HTTP_GUARD_PATTERN.sub(
        "await observePageWarnings(activePage);",
        code,
    )
    if normalized != code:
        normalized = _ensure_helper_import(normalized, "observePageWarnings")
    return normalized

def _normalize_ambiguous_placeholder_locators(code: str) -> str:
    """Restrict direct placeholder locators to actual editable controls.

    Some Vue/Element wrappers copy ``placeholder`` onto a surrounding ``div``.
    Playwright then resolves ``getByPlaceholder`` to both that wrapper and the
    nested input, causing strict-mode failures. Shared form helpers already
    handle this; this normalizer protects bounded Healer/local fallback code.
    """

    def replace(match: re.Match[str]) -> str:
        scope = match.group("scope")
        original = match.group(0)
        return f"{original}.and({scope}.locator('input, textarea')).first()"

    return DIRECT_PLACEHOLDER_STRING_LOCATOR_PATTERN.sub(replace, code)


def _normalize_legacy_text_click_helper(code: str) -> str:
    """Migrate the pre-DSL text click helper to the audited shared helper."""

    normalized = LEGACY_TEXT_CLICK_HELPER_PATTERN.sub("clickTextAndMaybeSwitchPage(", code)
    if normalized != code:
        normalized = _ensure_helper_import(normalized, "clickTextAndMaybeSwitchPage")
    return normalized


def _normalize_legacy_print_evaluate_blocks(code: str) -> str:
    def replace_print_block(match: re.Match[str]) -> str:
        indent = match.group("indent")
        return (
            f'{indent}await dismissObstructiveOverlays(activePage);\n'
            f'{indent}activePage = await clickTextAndMaybeSwitchPage(activePage, "出票并打印");\n\n'
            f'{indent}await expectActionCompleted(activePage, {{\n'
            f'{indent}  successTexts: ["出票成功", "购票成功", "操作成功", "打印成功", "出票并打印成功"],\n'
            f"{indent}}});"
        )

    if "Object.defineProperty" not in code or "print" not in code or ".evaluate" not in code:
        return code
    normalized = LEGACY_PRINT_EVALUATE_BLOCK_PATTERN.sub(replace_print_block, code)
    if normalized != code:
        normalized = _ensure_helper_import(normalized, "dismissObstructiveOverlays")
        normalized = _ensure_helper_import(normalized, "clickTextAndMaybeSwitchPage")
        normalized = _ensure_helper_import(normalized, "expectActionCompleted")
    return normalized


def _normalize_legacy_detail_panel_assertions(code: str) -> str:
    def replace_detail_panel_assertion(match: re.Match[str]) -> str:
        first = match.group("first")
        second = match.group("second")
        return (
            "\n  await expectPageOrPanelContains(activePage, [\n"
            f"    {first},\n"
            f"    {second},\n"
            "  ], { timeout: 30000 });"
        )

    normalized = LEGACY_DETAIL_PANEL_ASSERTION_PATTERN.sub(replace_detail_panel_assertion, code)
    if normalized != code:
        normalized = _ensure_helper_import(normalized, "expectPageOrPanelContains")
    return normalized


def _ensure_helper_import(code: str, helper_name: str) -> str:
    helper_import = re.compile(
        r"(?P<prefix>import\s+\{\s*)(?P<body>.*?)(?P<suffix>\}\s+from\s+['\"]\.\./helpers['\"]\s*;)",
        flags=re.S,
    )
    match = helper_import.search(code)
    if match and re.search(rf"\b{re.escape(helper_name)}\b", match.group("body")):
        return code

    def replace_import(match: re.Match[str]) -> str:
        body = match.group("body")
        if "\n" in body:
            updated_body = f"{body.rstrip()}\n  {helper_name},\n"
        else:
            updated_body = f"{body}, {helper_name}"
        return f"{match.group('prefix')}{updated_body}{match.group('suffix')}"

    return helper_import.sub(replace_import, code, count=1)


VALUE_TOKEN_PATTERN = r"([^\s,;\uff0c\uff1b\u3002]+)"
PASSWORD_TOKEN_PATTERN = r"([A-Za-z0-9!@#$%^&*._~+\-=]+)"
USERNAME_PATTERNS = (
    re.compile(
        r"(?:\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u90ae\u7bb1\u8d26\u53f7|\u624b\u673a\u53f7)"
        rf"\s*[:\uff1a=]\s*{VALUE_TOKEN_PATTERN}",
        flags=re.I,
    ),
    re.compile(rf"\b(?:username|user|account|email|mail)\s*[:\uff1a=]\s*{VALUE_TOKEN_PATTERN}", flags=re.I),
)
PASSWORD_PATTERNS = (
    re.compile(rf"(?:\u5bc6\u7801|\u53e3\u4ee4)\s*[:\uff1a=]\s*{VALUE_TOKEN_PATTERN}", flags=re.I),
    re.compile(rf"(?:\u5bc6\u7801|\u53e3\u4ee4)\s+{VALUE_TOKEN_PATTERN}", flags=re.I),
    re.compile(rf"(?:\u5bc6\u7801|\u53e3\u4ee4){PASSWORD_TOKEN_PATTERN}", flags=re.I),
    re.compile(rf"\b(?:password|passwd|pwd)\s*[:\uff1a=]\s*{VALUE_TOKEN_PATTERN}", flags=re.I),
)

PLATFORM_RUNTIME_AUTH_CONTRACT_PATTERN = re.compile(
    r"Platform runtime authentication contract:\s*.*?"
    r"End platform runtime authentication contract\.?",
    flags=re.I | re.S,
)
AUTHORITATIVE_PLATFORM_RUNTIME_KEYS = (
    "TEST_AUTH_STRATEGY",
    "TEST_BASE_URL",
    "TEST_USERNAME",
    "TEST_PASSWORD",
    "TEST_CAPTCHA",
    "TEST_PHONE",
    "TEST_SMS_CODE",
    "TEST_OTP",
    "TEST_MFA_CODE",
    "TEST_TOKEN",
    "TEST_AUTH_TOKEN",
)


def _runner_timeout_seconds() -> int:
    raw_value = os.getenv("RUNNER_TIMEOUT_SECONDS", "").strip()
    if not raw_value:
        return DEFAULT_RUNNER_TIMEOUT_SECONDS
    try:
        return max(30, int(raw_value))
    except ValueError:
        return DEFAULT_RUNNER_TIMEOUT_SECONDS


def _allow_npx_install() -> bool:
    return is_truthy(os.getenv("RUNNER_ALLOW_NPX_INSTALL"))


def _playwright_test_package_available() -> bool:
    try:
        completed = subprocess.run(
            ["node", "-e", "require.resolve('@playwright/test')"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _playwright_dependency_error() -> str | None:
    if _playwright_test_package_available():
        return None
    if _allow_npx_install():
        return None
    return (
        "Playwright Test is not installed locally, so Runner did not start. "
        "Install it once with `npm install -D @playwright/test` and then `npx playwright install`, "
        "or set `RUNNER_ALLOW_NPX_INSTALL=true` in .env to let Runner use `npx --yes` for package resolution. "
        "This guard prevents `npx playwright test` from hanging on an interactive install prompt."
    )


def _safe_spec_name(case_id: str = "") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", case_id.strip()).strip("-")
    return f"{cleaned or 'current'}.spec.ts"


def _sync_runner_helpers() -> None:
    """Keep Agent-owned helpers beside specs in a configurable runtime root."""
    if not SOURCE_HELPERS_DIR.is_dir():
        raise RuntimeError(f"Runner helper source directory is missing: {SOURCE_HELPERS_DIR}")
    if SOURCE_HELPERS_DIR.resolve() == RUNTIME_HELPERS_DIR.resolve():
        return
    with _HELPER_SYNC_LOCK:
        RUNTIME_HELPERS_DIR.mkdir(parents=True, exist_ok=True)
        for source in SOURCE_HELPERS_DIR.rglob("*"):
            if not source.is_file():
                continue
            relative = source.relative_to(SOURCE_HELPERS_DIR)
            target = RUNTIME_HELPERS_DIR / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def _configure_runner_proxy_env(env: dict[str, str], initial_url: str | None) -> None:
    """Honor NO_PROXY for Playwright, whose proxy bypass is inconsistent on loopback."""
    if not initial_url:
        return
    bypass = (
        env.get("RUNNER_PROXY_BYPASS", "").strip()
        or env.get("NO_PROXY", "").strip()
        or env.get("no_proxy", "").strip()
    )
    hostname = urlsplit(initial_url).hostname or ""
    if hostname and bypass and proxy_bypass_environment(hostname, {"no": bypass}):
        env["RUNNER_DISABLE_PROXY"] = "true"


def _runtime_credentials_from_instruction(instruction: str) -> dict[str, str]:
    credentials: dict[str, str] = {}
    # The platform contract describes where credentials come from. It never
    # contains literal credentials. In particular, account/password login must
    # not be interpreted as password="login".
    text = PLATFORM_RUNTIME_AUTH_CONTRACT_PATTERN.sub("", instruction or "")

    phone_match = PHONE_PATTERN.search(text)
    if phone_match:
        credentials["TEST_PHONE"] = phone_match.group("value")

    email_match = EMAIL_PATTERN.search(text)
    if email_match:
        credentials["TEST_USERNAME"] = email_match.group(1)

    if "TEST_USERNAME" not in credentials:
        for pattern in USERNAME_PATTERNS:
            match = pattern.search(text)
            if match:
                credentials["TEST_USERNAME"] = match.group(1)
                break

    for pattern in PASSWORD_PATTERNS:
        match = pattern.search(text)
        if match:
            credentials["TEST_PASSWORD"] = match.group(1)
            break

    for pattern in SECURITY_CODE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        code = match.group("value")
        credentials["TEST_SMS_CODE"] = code
        credentials["TEST_CAPTCHA"] = code
        credentials["TEST_OTP"] = code
        credentials["TEST_MFA_CODE"] = code
        break

    return credentials



def _runtime_credentials_for_runner(
    instruction: str,
    runtime_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve credentials with platform MCP values as the authoritative source.

    Platform Auto wraps the complete run in scoped_runtime_credentials and sets
    TEST_AUTH_STRATEGY. Those in-memory values must win over legacy best-effort
    parsing of a natural-language test goal.
    """
    credentials = {
        **_runtime_credentials_from_instruction(instruction),
        **(runtime_env or {}),
    }
    strategy = os.getenv("TEST_AUTH_STRATEGY", "").strip().lower()
    if strategy not in {"password_login", "username_password", "manual_token"}:
        return credentials

    for key in AUTHORITATIVE_PLATFORM_RUNTIME_KEYS:
        value = os.environ.get(key)
        if value:
            credentials[key] = value
    return credentials


def runtime_credentials_from_action_dsl(action_dsl: str) -> dict[str, str]:
    if not action_dsl.strip():
        return {}
    try:
        plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return {}
    credentials: dict[str, str] = {}
    for step in plan.steps:
        if isinstance(step, FillField):
            value_env = (
                step.value_env
                or env_name_from_placeholder(step.value)
                or credential_env_name_for_field(step.label)
            )
            if value_env:
                _add_runtime_secret(credentials, value_env, step.value)
            continue
        if not isinstance(step, LoginWithFields):
            continue
        uses_security_code = bool(
            step.sms_code
            or step.sms_code_env
            or step.otp
            or step.otp_env
            or step.mfa_code
            or step.mfa_code_env
        )
        username_env = step.username_env
        if (
            uses_security_code
            and username_env == "TEST_USERNAME"
            and step.username
            and re.fullmatch(r"1[3-9]\d{9}", step.username.strip())
        ):
            username_env = "TEST_PHONE"
        _add_runtime_secret(credentials, username_env, step.username)
        _add_runtime_secret(credentials, step.password_env, step.password)
        _add_runtime_secret(
            credentials,
            step.captcha_env or env_name_from_placeholder(step.captcha) or "TEST_CAPTCHA",
            step.captcha,
        )
        _add_runtime_secret(
            credentials,
            step.sms_code_env or env_name_from_placeholder(step.sms_code) or "TEST_SMS_CODE",
            step.sms_code,
        )
        _add_runtime_secret(
            credentials,
            step.otp_env or env_name_from_placeholder(step.otp) or "TEST_OTP",
            step.otp,
        )
        _add_runtime_secret(
            credentials,
            step.mfa_code_env or env_name_from_placeholder(step.mfa_code) or "TEST_MFA_CODE",
            step.mfa_code,
        )
    return credentials


def _add_runtime_secret(credentials: dict[str, str], env_name: str, value: str | None) -> None:
    if not value or env_name_from_placeholder(value):
        return
    credentials[env_name] = value


def _env_reference_has_literal_fallback(code: str, env_name: str) -> bool:
    pattern = re.compile(
        rf"process\.env\.{re.escape(env_name)}\s*\|\|\s*([\"'`])(?P<value>.+?)(?:\1)",
        flags=re.S,
    )
    match = pattern.search(code)
    return bool(match and match.group("value").strip())


def validate_generated_code_for_runner(
    code: str,
    runtime_env: dict[str, str] | None = None,
    *,
    check_runtime_env: bool = True,
    business_context: str = "",
) -> str | None:
    if not code.strip():
        return "Runner requires generated Playwright Test code."

    if "```" in code:
        return "Runner requires raw TypeScript code, not a Markdown fenced code block."

    if "@playwright/test" not in code:
        return "Runner requires a Playwright Test file that imports @playwright/test."

    if not PLAYWRIGHT_TEST_CALL_PATTERN.search(code):
        return (
            "Runner requires a complete Playwright Test spec with at least one `test(...)` call. "
            "The current code looks like a snippet or helper-only patch."
        )

    if not HELPER_IMPORT_PATTERN.search(code):
        return (
            "Runner requires deterministic helper-based generated code. "
            "Regenerate the test so it imports from '../helpers'."
        )

    if "<redacted>" in code:
        return (
            "Runner received redacted placeholder text inside the Playwright code. "
            "Regenerate the test or reload the original generated code; redacted report artifacts are not executable."
        )

    producer_contract_error = _validate_capture_order_number_contracts(code)
    if producer_contract_error:
        return producer_contract_error

    for pattern, reason in FORBIDDEN_CODE_PATTERNS:
        if pattern.search(code):
            return reason

    locator_risk_error = format_blocking_risk_error(
        analyze_generated_code(code, business_context=business_context)
    )
    if locator_risk_error:
        return locator_risk_error

    if check_runtime_env:
        configured_security_fields = [
            name
            for name in ("TEST_CAPTCHA", "TEST_SMS_CODE", "TEST_OTP", "TEST_MFA_CODE")
            if os.getenv(name) or (runtime_env or {}).get(name)
        ]
        if configured_security_fields and CAPTCHA_MFA_BLOCKER_PATTERN.search(code):
            return (
                "Runner rejected a blocker-only captcha/MFA observation because fixed runtime security "
                f"values are available in {', '.join(configured_security_fields)}. Generate and execute "
                "the requested login and business flow with those runtime fields; do not return a "
                "captcha_mfa blocker annotation as the test result."
            )

        missing_envs = [
            name
            for name in (
                "TEST_USERNAME",
                "TEST_PASSWORD",
                "TEST_PHONE",
                "TEST_SMS_CODE",
                "TEST_CAPTCHA",
                "TEST_OTP",
                "TEST_MFA_CODE",
            )
            if f"process.env.{name}" in code
            and not _env_reference_has_literal_fallback(code, name)
            and not (os.getenv(name) or (runtime_env or {}).get(name))
        ]
        if missing_envs:
            return (
                "Runner requires test credentials in .env because the generated test references "
                f"{', '.join(missing_envs)}. Provide them in the test goal or add TEST_USERNAME and TEST_PASSWORD "
                "to .env, then restart run_app.bat."
            )

    return None


def _validate_capture_order_number_contracts(code: str) -> str | None:
    """Second gate for code from cache, legacy codegen, or a TS-only patch."""

    calls = re.findall(r"captureOrderNumber\s*\([\s\S]{0,1600}?\n\s*\}\s*\);", code)
    for call in calls:
        required = ("contextKey", "sourceType", "sourceRef", "evidenceRef")
        for field in required:
            match = re.search(rf"\b{field}\s*:\s*(['\"])(?P<value>.*?)\1", call, flags=re.S)
            if not match or not match.group("value").strip():
                return f"FINAL_TS_VALIDATION_REJECTED: captureOrderNumber is missing non-empty {field}."
        source_type = re.search(r"\bsourceType\s*:\s*(['\"])(?P<value>.*?)\1", call, flags=re.S)
        if not source_type or source_type.group("value") not in {
            "network-response", "page-result", "table-delta", "receipt", "explicit-dom",
        }:
            return "FINAL_TS_VALIDATION_REJECTED: captureOrderNumber has an unsupported sourceType."
    return None


def validate_generated_code_syntax_for_runner(
    code: str,
    *,
    timeout_seconds: int = 30,
    business_context: str = "",
) -> str | None:
    """Load a generated spec through Playwright discovery without running the test body."""

    validation_error = validate_generated_code_for_runner(
        code,
        check_runtime_env=False,
        business_context=business_context,
    )
    if validation_error:
        return validation_error

    try:
        npx_command = resolve_npx_command()
    except Exception:
        return None

    if _playwright_dependency_error():
        return None

    GENERATED_TEST_DIR.mkdir(parents=True, exist_ok=True)
    _sync_runner_helpers()
    unique = datetime.now().strftime("%Y%m%d%H%M%S%f")
    spec_path = GENERATED_TEST_DIR / f"__healer_preflight_{os.getpid()}_{unique}.spec.ts"
    spec_path.write_text(code.strip() + "\n", encoding="utf-8")

    command = [npx_command]
    if _allow_npx_install():
        command.append("--yes")
    command.extend(
        [
            "playwright",
            "test",
            "--config",
            str(PLAYWRIGHT_CONFIG),
            spec_path.name,
            "--list",
        ]
    )

    env = os.environ.copy()
    env["CI"] = "true"
    env["npm_config_yes"] = "true"
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"
    env["RUNNER_TEST_DIR"] = str(GENERATED_TEST_DIR)
    env["NODE_PATH"] = os.pathsep.join(
        value
        for value in (str(PROJECT_ROOT / "node_modules"), env.get("NODE_PATH", ""))
        if value
    )

    try:
        completed = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5, timeout_seconds),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = redact_sensitive_text(exc.stdout or "")
        stderr = redact_sensitive_text(exc.stderr or "")
        details = "\n".join(part for part in (stdout, stderr) if part.strip())
        return (
            "Healer syntax preflight timed out while loading the repaired spec with "
            f"`npx playwright test --list`.\n{details[-4000:]}"
        ).strip()
    finally:
        try:
            spec_path.unlink()
        except OSError:
            pass

    if completed.returncode != 0:
        stdout = redact_sensitive_text(completed.stdout or "")
        stderr = redact_sensitive_text(completed.stderr or "")
        details = "\n".join(part for part in (stdout, stderr) if part.strip())
        if not details.strip():
            details = f"Playwright discovery exited with code {completed.returncode}."
        return (
            "Healer syntax preflight failed: `npx playwright test --list` could not load "
            f"the repaired spec.\n{details[-8000:]}"
        )

    return None


def _validate_generated_code(
    code: str,
    runtime_env: dict[str, str] | None = None,
    *,
    business_context: str = "",
) -> str | None:
    return validate_generated_code_for_runner(
        code,
        runtime_env,
        business_context=business_context,
    )


def _write_generated_spec(code: str, *, case_id: str = "") -> Path:
    GENERATED_TEST_DIR.mkdir(parents=True, exist_ok=True)
    _sync_runner_helpers()
    spec_path = GENERATED_TEST_DIR / _safe_spec_name(case_id)
    spec_path.write_text(code.strip() + "\n", encoding="utf-8")
    return spec_path


def _collect_files(root: Path, suffixes: set[str]) -> list[str]:
    if not root.exists():
        return []
    return sorted(
        str(path)
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in suffixes
    )


def _collect_error_context_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path) for path in root.rglob("error-context.md") if path.is_file())


def _collect_active_page_context_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path) for path in root.rglob("active-page-context.json") if path.is_file())


def _collect_active_page_snapshot_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path) for path in root.rglob("active-page-snapshot.txt") if path.is_file())


def _read_active_page_contexts(paths: list[str]) -> list[dict[str, object]]:
    contexts: list[dict[str, object]] = []
    for value in paths:
        path = Path(value)
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        payload["context_path"] = str(path)
        for key in ("current_url", "page_title", "error_message"):
            if key in payload:
                payload[key] = redact_sensitive_text(str(payload.get(key) or ""))
        contexts.append(payload)
    return contexts


def _active_page_context_texts(contexts: list[dict[str, object]]) -> list[str]:
    return [
        ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context, ensure_ascii=False)
        for context in contexts
    ]


def _read_error_context_texts(paths: list[str], *, max_chars: int = 25000) -> list[str]:
    texts: list[str] = []
    for raw_path in paths[:3]:
        path = Path(raw_path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        texts.append(redact_sensitive_text(text[:max_chars]))
    return texts


def _read_active_page_snapshot_texts(
    paths: list[str],
    *,
    max_chars: int = 50000,
) -> list[str]:
    texts: list[str] = []
    for raw_path in paths[:3]:
        path = Path(raw_path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            texts.append(redact_sensitive_text(text[:max_chars]))
    return texts


def _extract_page_warnings(*texts: str) -> list[str]:
    warnings: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for line in str(text or "").splitlines():
            if PAGE_WARNING_PREFIX not in line:
                continue
            payload = line.split(PAGE_WARNING_PREFIX, 1)[1].strip()
            message = payload
            url = ""
            try:
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    message = str(parsed.get("message") or "页面出现非阻断性异常提示").strip()
                    url = str(parsed.get("url") or "").strip()
            except json.JSONDecodeError:
                pass
            warning = f"{message}（{url}）" if url else message
            warning = redact_sensitive_text(warning)
            if warning and warning not in seen:
                seen.add(warning)
                warnings.append(warning)
    return warnings


def _without_page_warning_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if PAGE_WARNING_PREFIX not in line)

def _has_target_http_failure_evidence(text: str, marker: str) -> bool:
    escaped = re.escape(marker)
    patterns = (
        rf"(?im)^\s*(?:-\s*)?(?:received string|unexpected value|body text)\s*:?\s*[^\n]*{escaped}",
        rf"(?im)^\s*-\s*text\s*:\s*[^\n]*{escaped}",
        rf"(?i)(?:{escaped}[^\n]{{0,200}}safeline|safeline[^\n]{{0,200}}{escaped})",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def target_http_failure_details(*texts: str) -> dict[str, str | int] | None:
    """Return a user-facing classification only for observed target HTTP pages.

    Generated specs contain a static 4xx/5xx guard. Requiring received body or
    snapshot evidence avoids classifying that source regex itself as an outage.
    """

    combined = _without_page_warning_lines(
        "\n".join(str(text or "") for text in texts if str(text or "").strip())
    )
    lower = combined.lower()
    for marker, status, label, cause, diagnosis, suggestion in TARGET_HTTP_FAILURES:
        if marker not in lower or not _has_target_http_failure_evidence(combined, marker):
            continue
        provider = "SafeLine WAF" if "safeline" in lower else ""
        return {
            "status": status,
            "label": label,
            "provider": provider,
            "cause": cause,
            "diagnosis": diagnosis,
            "suggestion": suggestion,
        }
    return None


def target_http_failure_summary_zh(*texts: str) -> str:
    details = target_http_failure_details(*texts)
    if not details:
        return ""
    provider = f"（{details['provider']} 返回）" if details["provider"] else ""
    return (
        f"目标站点访问失败：服务器返回 {details['label']}{provider}。"
        f"{details['cause']}{details['diagnosis']}{details['suggestion']}"
    )


def target_http_failure_message_zh(*texts: str) -> str:
    details = target_http_failure_details(*texts)
    if not details:
        return ""
    provider = f"（{details['provider']} 返回）" if details["provider"] else ""
    return "\n".join(
        [
            f"目标站点访问失败：服务器返回 {details['label']}{provider}。",
            f"原因：{details['cause']}",
            f"判断：{details['diagnosis']}",
            f"建议：{details['suggestion']}",
        ]
    )


def _failure_headline(stdout: str, stderr: str) -> str:
    combined = "\n".join(part for part in (stdout, stderr) if part.strip())
    target_http_summary = target_http_failure_summary_zh(combined)
    if target_http_summary:
        return target_http_summary
    match = FAILURE_LINE_PATTERN.search(combined)
    if match:
        return f"{match.group(1)}: {match.group(2).strip()}"

    for line in combined.splitlines():
        stripped = line.strip()
        if stripped and any(marker in stripped.lower() for marker in ("net::", "failed", "timeout", "not found")):
            return stripped

    return ""


def _runner_summary(success: bool, exit_code: int | None, headline: str = "") -> str:
    if success:
        return "测试通过：Playwright Test 全部断言已通过，退出码为 0。"
    if headline:
        return f"测试未通过：{headline}"
    if exit_code is not None:
        return f"测试未通过：Playwright Test 退出码为 {exit_code}。"
    return "测试未通过：Playwright Test 未能正常启动或未产生退出码。"


def _report_path(path: str) -> str:
    return path.replace("\\", "/")


def _report_value(value: object | None, default: str = "未记录") -> str:
    text = "" if value is None else str(value).strip()
    return redact_sensitive_text(text) if text else default


def _screenshot_title(path: str) -> str:
    name = Path(path).stem.lower()
    labels = {
        "login-page": "登录页",
        "after-login-home": "登录后首页",
        "after-login-workbench": "登录后工作台",
        "government-portal-quick-entry": "政务门户快捷入口",
        "information-service-new-page": "信息服务新页面",
        "agricultural-info-publish-list": "农业信息发布列表",
        "app-allocation-page": "应用分配页面",
        "final-view-dialog": "最终查看弹窗",
        "test-failed-1": "失败现场截图 1",
        "test-failed-2": "失败现场截图 2",
    }
    if name in labels:
        return labels[name]
    cleaned = re.sub(r"[-_]+", " ", name).strip()
    return cleaned or Path(path).name


def _extract_instruction_case_step_records(instruction: str) -> list[dict[str, str]]:
    """Read platform-authored business actions and expected results."""

    lines = (instruction or "").splitlines()
    in_steps_section = False
    records: list[dict[str, str]] = []
    for index, line in enumerate(lines):
        heading = re.match(r"^\s*#{1,6}\s*(.+?)\s*$", line)
        if heading:
            title = heading.group(1).strip().lower()
            in_steps_section = title in {
                "步骤与预期",
                "测试步骤与预期结果",
                "steps and expected results",
            }
            continue
        if not in_steps_section:
            continue
        match = re.match(
            r"^\s*\d+[.、)]\s*(?:步骤\s*[:：]\s*)?(?P<action>.+?)\s*$",
            line,
        )
        if not match:
            continue
        action = redact_sensitive_text(match.group("action")).strip()
        if action and action not in {"（未提供操作）", "(未提供操作)"}:
            expected = ""
            if index + 1 < len(lines):
                expected_match = re.match(
                    r"^\s*预期\s*[:：]\s*(.+?)\s*$",
                    lines[index + 1],
                )
                if expected_match:
                    expected = redact_sensitive_text(expected_match.group(1)).strip()
            records.append({"action": action, "expected": expected})
    return records[:30]


def _extract_instruction_case_steps(instruction: str) -> list[str]:
    return [record["action"] for record in _extract_instruction_case_step_records(instruction)]


def _quoted_argument(expression: str, method: str) -> str | None:
    match = re.search(
        rf"{re.escape(method)}\s*\(\s*([\"'`])(?P<value>.+?)\1",
        expression,
        flags=re.I,
    )
    return match.group("value").strip() if match else None


def _playwright_target_description(expression: str) -> str:
    safe_expression = expression.strip()
    text = _quoted_argument(safe_expression, "getByText")
    if text:
        return f"页面文本“{text}”"
    label = _quoted_argument(safe_expression, "getByLabel")
    if label:
        return f"标记为“{label}”的输入项"
    placeholder = _quoted_argument(safe_expression, "getByPlaceholder")
    if placeholder:
        return f"提示为“{placeholder}”的输入框"

    role = re.search(
        r"getByRole\s*\(\s*([\"'`])(?P<role>.+?)\1"
        r"(?:\s*,\s*\{.*?name\s*:\s*([\"'`])(?P<name>.+?)\3.*?\})?",
        safe_expression,
        flags=re.I | re.S,
    )
    if role:
        role_labels = {
            "button": "按钮",
            "link": "链接",
            "textbox": "输入框",
            "checkbox": "复选框",
            "dialog": "弹窗",
            "heading": "标题",
        }
        name = f"“{role.group('name')}”" if role.group('name') else "目标"
        return f"{name}{role_labels.get(role.group('role').lower(), '页面元素')}"

    if re.search(
        r"\b(?:activePage|page)\s*\.\s*locator\s*\(\s*[\"'`]body[\"'`]",
        safe_expression,
        flags=re.I,
    ):
        return "页面内容"
    if re.search(r"\b(?:activePage|page)\b", safe_expression, flags=re.I):
        return "当前页面"
    if re.search(r"\b(?:modal|dialog|drawer|panel)\b", safe_expression, flags=re.I):
        return "弹窗或详情区域"
    return "目标页面元素"


def _playwright_assertion_description(assertion: str) -> str:
    descriptions = {
        "tobevisible": "可见",
        "tobehidden": "已隐藏",
        "tobeenabled": "可操作",
        "tobedisabled": "已禁用",
        "tobechecked": "已选中",
        "tohaveurl": "已进入目标页面",
        "tohavetext": "显示指定文本",
        "tocontaintext": "包含指定文本",
        "tohavevalue": "已填写指定内容",
        "tohavetitle": "标题符合预期",
    }
    return descriptions.get(assertion.lower(), "符合预期")


def _humanize_playwright_expression(text: str) -> str | None:
    safe_text = redact_sensitive_text(text).strip()
    safe_text = re.sub(r"^await\s+", "", safe_text, flags=re.I)
    if not safe_text:
        return None

    validation = re.match(
        r"^(?:validate|验证)\s+(.+?)(?:\s+满足\s+([A-Za-z][A-Za-z0-9_.]*))?$",
        safe_text,
        flags=re.I,
    )
    if validation and re.search(
        r"locator|getBy|activePage|\bpage\b|to[A-Z]",
        validation.group(1),
        flags=re.I,
    ):
        target = _playwright_target_description(validation.group(1))
        if validation.group(2):
            return f"验证{target}{_playwright_assertion_description(validation.group(2))}"
        return f"验证{target}符合预期"

    expectation = re.search(
        r"expect\s*\(\s*(?P<target>[\s\S]+?)\s*\)\s*"
        r"(?P<not>\.\s*not\s*)?\.\s*(?P<assertion>to[A-Za-z]+)\b",
        safe_text,
        flags=re.I,
    )
    if expectation:
        target = _playwright_target_description(expectation.group("target"))
        assertion = _playwright_assertion_description(expectation.group("assertion"))
        return f"验证{target}{'不应' if expectation.group('not') else ''}{assertion}"

    click_text = re.search(
        r"clickTextAndMaybeSwitchPage\s*\(\s*[^,]+,\s*([\"'`])(?P<text>.+?)\1(?P<options>[\s\S]*)\)",
        safe_text,
        flags=re.I,
    )
    if click_text:
        scope = re.search(
            r"scopeText\s*:\s*([\"'`])(?P<scope>.+?)\1",
            click_text.group("options"),
            flags=re.I,
        )
        return (
            f"在“{scope.group('scope')}”区域中点击“{click_text.group('text')}”"
            if scope
            else f"点击“{click_text.group('text')}”"
        )

    if re.search(r"closeModal\s*\(", safe_text, flags=re.I):
        return "关闭当前弹窗或对话框"
    if re.search(r"expectModalOpen\s*\(", safe_text, flags=re.I):
        return "验证弹窗或对话框已打开"
    if re.search(r"expectModalClosed\s*\(", safe_text, flags=re.I):
        return "验证弹窗或对话框已关闭"
    if re.search(r"\b(?:activePage|page)\s*\.\s*goto\s*\(", safe_text, flags=re.I):
        return "打开目标页面"
    if re.search(r"\b(?:activePage|page)\s*\.(?:fill|type)\s*\(", safe_text, flags=re.I):
        return "在页面输入测试数据"
    if re.search(r"\b(?:activePage|page)\s*\.\s*click\s*\(", safe_text, flags=re.I):
        return "点击页面目标元素"
    return None


def _extract_generated_test_steps(code: str) -> list[str]:
    steps: list[str] = []

    if "loginWithFields(" in code:
        steps.append("使用测试账号登录系统，并按需求填写验证码等登录字段。")

    for match in re.finditer(
        r"clickTextAndMaybeSwitchPage\s*\(\s*[^,]+,\s*([\"'`])(?P<text>.+?)\1(?P<options>[\s\S]*?)\)",
        code,
        flags=re.I,
    ):
        scope = re.search(
            r"scopeText\s*:\s*([\"'`])(?P<scope>.+?)\1",
            match.group("options"),
            flags=re.I,
        )
        steps.append(
            f"在“{scope.group('scope')}”区域中点击“{match.group('text')}”。"
            if scope
            else f"点击“{match.group('text')}”。"
        )

    for match in re.finditer(r"click(?:MenuItem|SidebarItem|SidebarGroup)\([^,]+,\s*([\"'])(?P<text>.+?)\1", code):
        steps.append(f"点击菜单项：{match.group('text')}。")

    for match in re.finditer(
        r"expect\(\s*(?P<target>[\s\S]+?)\s*\)(?P<not>\.\s*not\s*)?\.\s*(?P<assertion>to[A-Za-z]+)\s*\(",
        code,
        flags=re.I,
    ):
        humanized = _humanize_playwright_expression(
            f"expect({match.group('target')})"
            f"{'.not' if match.group('not') else ''}.{match.group('assertion')}"
        )
        if humanized:
            steps.append(humanized)

    page_or_panel_pattern = re.compile(r"expectPageOrPanelContains\([^,]+,\s*\[(?P<body>.*?)\]", flags=re.S)
    for match in page_or_panel_pattern.finditer(code):
        texts = re.findall(r"([\"'])(?P<text>.+?)\1", match.group("body"))
        if texts:
            joined = "、".join(text for _, text in texts[:3])
            steps.append(f"验证页面、弹窗或详情区域包含：{joined}。")
        else:
            steps.append("验证页面、弹窗或详情区域包含期望业务内容。")

    table_action_pattern = re.compile(
        r"clickTableRowAction\([^,]+,\s*\{(?P<body>.*?)\}\s*\)",
        flags=re.S,
    )
    for match in table_action_pattern.finditer(code):
        body = match.group("body")
        row = re.search(r"\brow:\s*(\d+)", body)
        serial = re.search(r"\bserial:\s*([\"'])(?P<text>.+?)\1", body)
        business_text = re.search(r"\browText:\s*([\"'])(?P<text>.+?)\1", body)
        action = re.search(r"\bactionText:\s*([\"'])(?P<text>.+?)\1", body)
        table = re.search(r"\btableHint:\s*([\"'])(?P<text>.+?)\1", body)
        target_parts = []
        if serial:
            target_parts.append(f"序号“{serial.group('text')}”")
        if business_text:
            target_parts.append(f"文本“{business_text.group('text')}”")
        if row and not target_parts:
            target_parts.append(f"第 {row.group(1)} 行")
        target_text = "、".join(target_parts) if target_parts else "目标行"
        action_text = action.group("text") if action else "目标操作"
        table_text = table.group("text") if table else "目标表格"
        steps.append(f"在“{table_text}”中定位{target_text}，点击右侧“{action_text}”。")

    modal_pattern = re.compile(r"expectModalOpen\([^,]+,\s*\{(?P<body>.*?)\}\s*\)", flags=re.S)
    for match in modal_pattern.finditer(code):
        body = match.group("body")
        title = re.search(r"\btitle:\s*([\"'])(?P<text>.+?)\1", body)
        if title:
            steps.append(f"验证标题包含“{title.group('text')}”的弹窗已打开。")
        else:
            steps.append("验证页面出现期望的弹窗或对话框。")

    close_modal_pattern = re.compile(r"closeModal\([^,]+(?:,\s*\{(?P<body>.*?)\}\s*)?\)", flags=re.S)
    for match in close_modal_pattern.finditer(code):
        body = match.group("body") or ""
        title = re.search(r"\btitle:\s*([\"'])(?P<text>.+?)\1", body)
        if title:
            steps.append(f"关闭标题包含“{title.group('text')}”的弹窗。")
        else:
            steps.append("关闭当前打开的弹窗或对话框。")

    closed_modal_pattern = re.compile(r"expectModalClosed\([^,]+(?:,\s*\{(?P<body>.*?)\}\s*)?\)", flags=re.S)
    for match in closed_modal_pattern.finditer(code):
        body = match.group("body") or ""
        title = re.search(r"\btitle:\s*([\"'])(?P<text>.+?)\1", body)
        if title:
            steps.append(f"验证标题包含“{title.group('text')}”的弹窗已关闭。")
        else:
            steps.append("验证弹窗或对话框已关闭。")

    screenshot_names = re.findall(r"takeEvidenceScreenshot\([^,]+,\s*([\"'])(?P<name>.+?)\1", code)
    for _, name in screenshot_names:
        steps.append(f"采集过程截图：{name}。")

    deduped: list[str] = []
    seen: set[str] = set()
    for step in steps:
        if step not in seen:
            seen.add(step)
            deduped.append(step)
    return deduped[:30]


def _localized_runner_steps(steps: list[str]) -> list[str]:
    localized: list[str] = []
    for step in steps:
        humanized = _humanize_playwright_expression(step)
        if humanized:
            localized.append(humanized)
        elif "Runner wrote generated spec" in step:
            localized.append(f"写入本次生成的 Playwright 测试文件：{step.split(' to ', 1)[-1].rstrip('.')}")
        elif "Runner output directory" in step:
            localized.append(f"创建 Playwright 输出目录：{step.split(': ', 1)[-1].rstrip('.')}")
        elif "headed mode enabled" in step:
            localized.append("使用有头浏览器模式执行，运行过程中可观察浏览器变化。")
        elif "headless mode" in step or "default headless" in step:
            localized.append("使用无头浏览器模式执行。")
        elif "without LLM or MCP" in step:
            localized.append("使用纯 Playwright Test 执行，不调用 LLM，也不调用 MCP。")
        elif "Runner evidence file:" in step:
            localized.append(f"收集运行证据：{step.split(':', 1)[-1].strip()}")
        elif step.strip():
            localized.append(redact_sensitive_text(step))
    return localized


def _report_step_keyword(action: str) -> str:
    if action.startswith("验证"):
        return "验证"
    if action.startswith("点击") or "点击" in action:
        return "点击"
    if action.startswith("关闭"):
        return "关闭"
    if action.startswith("输入") or "输入" in action:
        return "输入"
    if action.startswith("打开"):
        return "打开"
    return "操作"


def _is_user_facing_report_step(step: str) -> bool:
    normalized = step.strip()
    if not normalized:
        return False
    infrastructure_prefixes = (
        "写入本次生成的 Playwright 测试文件：",
        "创建 Playwright 输出目录：",
        "使用有头浏览器模式执行。",
        "使用无头浏览器模式执行。",
        "使用纯 Playwright Test 执行，",
        "收集运行证据：",
        "Runner ",
    )
    return not normalized.startswith(infrastructure_prefixes)


def _resolved_report_status(
    *,
    success: bool,
    requested_status: str,
    error: str | None,
) -> str:
    if requested_status in {"passed", "failed", "error", "skipped", "cancelled"}:
        return requested_status
    if success:
        return "passed"
    if error and "cancel" in error.lower():
        return "cancelled"
    return "failed"


def _natural_report_summary(status: str, summary: str, error: str | None) -> str:
    raw = redact_sensitive_text(summary).strip()
    technical = bool(
        re.search(
            r"activePage|locator\s*\(|getBy[A-Za-z]+\s*\(|to[A-Z]|Traceback|Error:|net::|Runner could not|Runner timed out|exit code",
            raw,
            flags=re.I,
        )
    )
    if raw and not technical and len(raw) <= 500:
        return raw
    if status == "passed":
        return "所有已执行步骤和断言均符合预期。"
    if status == "failed":
        return "实际结果与用例预期不一致，请查看失败定位。"
    if status == "cancelled":
        return "本次测试已取消：运行在完成前被停止。"
    if status == "skipped":
        return "本次测试未执行：当前运行条件未满足。"
    return "本次测试未完成：执行环境、认证或测试脚本未能正常完成，暂时无法判断功能是否正常。"


def build_agent_report_data(
    *,
    success: bool,
    summary: str,
    instruction: str,
    initial_url: str | None,
    case_id: str,
    generated_code: str = "",
    steps: list[str] | None = None,
    screenshots: list[str] | None = None,
    trace_paths: list[str] | None = None,
    videos: list[str] | None = None,
    error_context_paths: list[str] | None = None,
    page_snapshot_paths: list[str] | None = None,
    error: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    duration_seconds: float | None = None,
    status: str = "",
) -> dict[str, object]:
    """Build the structured Agent report consumed by Markdown and MCP clients."""

    resolved_status = _resolved_report_status(
        success=success,
        requested_status=status,
        error=error,
    )
    natural_summary = _natural_report_summary(resolved_status, summary, error)
    authored_records = _extract_instruction_case_step_records(instruction)
    generated_steps = _extract_generated_test_steps(generated_code)
    if authored_records:
        report_inputs = [
            {
                "action": record["action"],
                "expected": record["expected"] or "步骤应成功完成",
            }
            for record in authored_records
        ]
    else:
        fallback_steps = generated_steps or _localized_runner_steps(steps or [])
        report_inputs = [
            {"action": step, "expected": "步骤应成功完成"}
            for step in fallback_steps
            if _is_user_facing_report_step(step)
        ]

    report_steps: list[dict[str, object]] = []
    failure_index = len(report_inputs) - 1 if resolved_status == "failed" and report_inputs else -1
    for index, report_input in enumerate(report_inputs):
        if resolved_status == "passed":
            step_status = "passed"
            actual = "步骤已成功完成"
        elif resolved_status == "failed":
            if index < failure_index:
                step_status = "passed"
                actual = "步骤已成功完成"
            elif index == failure_index:
                step_status = "failed"
                actual = "实际结果与用例预期不一致"
            else:
                step_status = "skipped"
                actual = "该步骤未执行"
        else:
            step_status = "skipped"
            actual = "该步骤未执行"
        report_steps.append(
            {
                "index": index,
                "keyword": _report_step_keyword(report_input["action"]),
                "businessAction": report_input["action"],
                "expectedResult": report_input["expected"],
                "actualResult": actual,
                "status": step_status,
                "durationMs": None,
                "technicalDetail": redact_sensitive_text(error) if step_status == "failed" and error else None,
            }
        )

    failures: list[dict[str, object]] = []
    if resolved_status != "passed":
        status_labels = {
            "failed": ("测试不通过", "业务断言不符"),
            "error": ("执行错误", "脚本执行错误"),
            "skipped": ("未执行", "原因待确认"),
            "cancelled": ("已取消", "原因待确认"),
        }
        title, category = status_labels.get(resolved_status, ("测试未完成", "原因待确认"))
        last_step = report_steps[-1] if report_steps else None
        failures.append(
            {
                "title": title,
                "conclusion": natural_summary,
                "expectedResult": str(last_step.get("expectedResult")) if last_step else "用例步骤和断言应符合预期",
                "actualResult": natural_summary,
                "stepText": str(last_step.get("businessAction")) if last_step else None,
                "category": category,
                "technicalDetail": redact_sensitive_text(error) if error else None,
            }
        )

    def iso(value: datetime | None) -> str:
        return value.isoformat(timespec="milliseconds") if value else ""

    return {
        "schemaVersion": 1,
        "caseId": case_id,
        "initialUrl": initial_url or "",
        "status": resolved_status,
        "conclusion": {
            "title": {
                "passed": "测试通过",
                "failed": "测试不通过",
                "error": "执行错误",
                "skipped": "未执行",
                "cancelled": "已取消",
            }.get(resolved_status, "测试未完成"),
            "message": natural_summary,
            "needsAttention": resolved_status != "passed",
        },
        "timing": {
            "startedAt": iso(started_at),
            "finishedAt": iso(finished_at),
            "durationMs": round(duration_seconds * 1000) if duration_seconds is not None else None,
        },
        "steps": report_steps,
        "failures": failures,
        "evidence": {
            "screenshots": [str(item) for item in (screenshots or []) if str(item).strip()],
            "tracePaths": [str(item) for item in (trace_paths or []) if str(item).strip()],
            "videos": [str(item) for item in (videos or []) if str(item).strip()],
            "errorContextPaths": [str(item) for item in (error_context_paths or []) if str(item).strip()],
            "pageSnapshotPaths": [str(item) for item in (page_snapshot_paths or []) if str(item).strip()],
        },
    }


def _last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _build_runner_report(
    *,
    success: bool,
    summary: str,
    exit_code: int | None,
    instruction: str,
    initial_url: str | None,
    case_id: str,
    spec_path: str = "",
    output_dir: str = "",
    command: list[str] | None = None,
    stdout: str = "",
    stderr: str = "",
    trace_paths: list[str] | None = None,
    screenshots: list[str] | None = None,
    videos: list[str] | None = None,
    error_context_paths: list[str] | None = None,
    active_page_contexts: list[dict[str, object]] | None = None,
    page_snapshot_paths: list[str] | None = None,
    steps: list[str] | None = None,
    warnings: list[str] | None = None,
    blocking_conditions: list[dict[str, str]] | None = None,
    failure_diagnostics: list[RunnerFailureDiagnostic] | None = None,
    generated_code: str = "",
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    duration_seconds: float | None = None,
    error: str | None = None,
    status: str = "",
    report_data_sink: dict[str, object] | None = None,
) -> str:
    trace_paths = trace_paths or []
    screenshots = screenshots or []
    videos = videos or []
    error_context_paths = error_context_paths or []
    active_page_contexts = active_page_contexts or []
    page_snapshot_paths = page_snapshot_paths or []
    steps = steps or []
    warnings = warnings or []
    blocking_conditions = blocking_conditions or []
    failure_diagnostics = failure_diagnostics or []
    command = command or []

    report_data = build_agent_report_data(
        success=success,
        summary=summary,
        instruction=instruction,
        initial_url=initial_url,
        case_id=case_id,
        generated_code=generated_code,
        steps=steps,
        screenshots=screenshots,
        trace_paths=trace_paths,
        videos=videos,
        error_context_paths=error_context_paths,
        page_snapshot_paths=page_snapshot_paths,
        error=error,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration_seconds,
        status=status,
    )
    if report_data_sink is not None:
        report_data_sink.update(report_data)

    conclusion_data = report_data.get("conclusion")
    result_label = (
        str(conclusion_data.get("title") or "测试未完成")
        if isinstance(conclusion_data, dict)
        else "测试未完成"
    )
    started = started_at.strftime("%Y-%m-%d %H:%M:%S") if started_at else "未记录"
    finished = finished_at.strftime("%Y-%m-%d %H:%M:%S") if finished_at else "未记录"
    duration = f"{duration_seconds:.1f} 秒" if duration_seconds is not None else "未记录"

    lines = [
        "# Runner 测试执行报告",
        "",
        "- 报告格式版本：v1",
        "",
        "## 一、执行结论",
        f"- 结论：{result_label}",
        f"- 摘要：{_report_value(conclusion_data.get('message') if isinstance(conclusion_data, dict) else summary)}",
        f"- 退出码：{_report_value(exit_code)}",
        f"- 开始时间：{started}",
        f"- 结束时间：{finished}",
        f"- 执行耗时：{duration}",
        "",
        "## 二、测试目标",
        f"- 用例 ID：{_report_value(case_id, '未指定')}",
        f"- 目标地址：{_report_value(initial_url)}",
        f"- 用户需求：{_report_value(instruction)}",
        "",
        "## 三、执行环境",
        "- 执行方式：Playwright Test 确定性执行",
        "- LLM/MCP：Runner 阶段未调用 LLM，也未调用 MCP",
        f"- 测试文件：{_report_value(spec_path)}",
        f"- Playwright 输出目录：{_report_value(output_dir)}",
    ]
    if command:
        lines.append(f"- 执行命令：`{' '.join(command)}`")

    lines.extend(["", "## 四、执行步骤"])
    report_steps = report_data.get("steps")
    if isinstance(report_steps, list) and report_steps:
        for index, step in enumerate(report_steps, start=1):
            if not isinstance(step, dict):
                continue
            lines.append(f"{index}. {step.get('businessAction') or '未记录业务动作'}")
            lines.append(f"   预期：{step.get('expectedResult') or '未记录预期结果'}")
            lines.append(f"   实际：{step.get('actualResult') or '未记录实际结果'}")
    else:
        lines.append("未记录可展示的业务执行步骤。")

    lines.extend(["", "## 五、关键证据截图"])
    if screenshots:
        for index, path in enumerate(screenshots[:MAX_REPORT_SCREENSHOTS], start=1):
            title = _screenshot_title(path)
            markdown_path = _report_path(path)
            lines.extend(
                [
                    f"### 截图 {index}：{title}",
                    f"![{title}]({markdown_path})",
                    f"- 文件：`{markdown_path}`",
                    "",
                ]
            )
        if len(screenshots) > MAX_REPORT_SCREENSHOTS:
            lines.append(f"另有 {len(screenshots) - MAX_REPORT_SCREENSHOTS} 张截图未在报告正文中展开。")
    else:
        lines.append("本次运行未收集到截图文件。")

    lines.extend(["", "## 六、问题定位"])
    report_failures = report_data.get("failures")
    if isinstance(report_failures, list) and report_failures:
        for index, failure in enumerate(report_failures, start=1):
            if not isinstance(failure, dict):
                continue
            lines.extend(
                [
                    f"### 问题 {index}：{failure.get('title') or '测试未通过'}",
                    f"- 结论：{failure.get('conclusion') or '未获得有效结论'}",
                    f"- 预期结果：{failure.get('expectedResult') or '未记录预期结果'}",
                    f"- 实际结果：{failure.get('actualResult') or '未记录实际结果'}",
                    f"- 失败步骤：{failure.get('stepText') or '未定位到具体步骤'}",
                    f"- 问题归类：{failure.get('category') or '原因待确认'}",
                ]
            )
            if failure.get("technicalDetail"):
                lines.append(f"- 技术详情：{failure['technicalDetail']}")
    else:
        lines.append("本次运行没有需要处理的问题。")

    lines.extend(["", "## 七、结果分析"])
    if success:
        lines.extend(
            [
                "本次自动化执行已完成，Playwright Test 返回退出码 0。",
                "所有在生成测试中定义的关键操作和断言均已通过。Runner 结果可作为本次测试的最终 PASS 依据。",
            ]
        )
    else:
        lines.append("本次自动化执行未通过。Runner 结果可作为本次测试的最终 FAIL 依据。")
        if error:
            lines.append(f"- 失败原因：{_report_value(error)}")
        if stdout:
            lines.append(f"- 标准输出摘要：{_report_value(_failure_headline(stdout, stderr) or _last_nonempty_line(stdout))}")
        if stderr:
            lines.append(f"- 标准错误摘要：{_report_value(_last_nonempty_line(stderr))}")

    if blocking_conditions:
        lines.extend(["", "### 意外阻断条件"])
        lines.append("以下页面状态不在 Test Goal 中，且已阻止主测试流程继续；系统未擅自执行改密、解锁或额外身份认证。")
        for index, condition in enumerate(blocking_conditions, start=1):
            lines.extend(
                [
                    f"#### 阻断 {index}：{_report_value(condition.get('title'), '意外页面阻断')}",
                    f"- 类型：{_report_value(condition.get('category'))}",
                    f"- 页面提示：{_report_value(condition.get('message'))}",
                    f"- 对测试的影响：{_report_value(condition.get('impact'))}",
                    f"- 建议处理：{_report_value(condition.get('recommendation'))}",
                ]
            )
            if condition.get("url"):
                lines.append(f"- 发生地址：{_report_value(condition.get('url'))}")

    if failure_diagnostics:
        lines.extend(["", "### 结构化失败诊断"])
        for index, diagnostic in enumerate(failure_diagnostics, start=1):
            lines.extend(
                [
                    f"#### 诊断 {index}：{_report_value(diagnostic.failure_type)}",
                    f"- 失败阶段：{_report_value(diagnostic.failure_stage)}",
                    f"- 说明：{_report_value(diagnostic.message)}",
                    f"- 候选数：{diagnostic.candidate_count}（可见 {diagnostic.visible_count}）",
                    f"- 建议修复：{_report_value(diagnostic.recommended_repair)}",
                ]
            )
            if (
                "table" in diagnostic.failure_stage.lower()
                or diagnostic.logical_candidate_count
                or diagnostic.dom_clone_count
                or diagnostic.dom_candidate_count
            ):
                lines.append(
                    "- 表格候选："
                    f"逻辑行 {diagnostic.logical_candidate_count}，"
                    f"DOM 克隆 {diagnostic.dom_clone_count}，"
                    f"DOM 总候选 {diagnostic.dom_candidate_count}。"
                )
            if diagnostic.current_url:
                lines.append(f"- 当前地址：{_report_value(diagnostic.current_url)}")
            if diagnostic.page_title:
                lines.append(f"- 页面标题：{_report_value(diagnostic.page_title)}")
            if diagnostic.code_location:
                lines.append(f"- 失败代码位置：`{_report_value(diagnostic.code_location)}`")
            if diagnostic.source_line:
                lines.append(f"- 失败代码：`{_report_value(diagnostic.source_line)}`")
            if diagnostic.screenshot_path:
                lines.append(f"- activePage 截图：`{_report_path(diagnostic.screenshot_path)}`")
            if diagnostic.page_snapshot_path:
                lines.append(f"- activePage 页面快照：`{_report_path(diagnostic.page_snapshot_path)}`")
            if diagnostic.semantic_target:
                lines.append(
                    "- 语义目标：`" + json.dumps(diagnostic.semantic_target, ensure_ascii=False) + "`"
                )
            if diagnostic.original_strategy:
                lines.append(
                    "- 原始匹配策略：`" + json.dumps(diagnostic.original_strategy, ensure_ascii=False) + "`"
                )
            if diagnostic.run_context:
                lines.append(
                    "- Run Context：`" + json.dumps(diagnostic.run_context, ensure_ascii=False) + "`"
                )
            if diagnostic.candidates:
                lines.extend(
                    [
                        "- 候选元素：",
                        "```json",
                        json.dumps(diagnostic.candidates, ensure_ascii=False, indent=2),
                        "```",
                    ]
                )

    if warnings:
        lines.extend(["", "### 非阻断性页面告警"])
        lines.append("以下页面提示已记录，但未单独导致测试中止；最终 PASS/FAIL 仍由业务步骤和断言决定。")
        lines.extend(f"- {_report_value(warning)}" for warning in warnings)

    if active_page_contexts:
        lines.extend(["", "### activePage 失败上下文"])
        for index, context in enumerate(active_page_contexts, start=1):
            lines.extend(
                [
                    f"#### activePage {index}",
                    f"- URL：{_report_value(context.get('current_url'))}",
                    f"- 标题：{_report_value(context.get('page_title'))}",
                    f"- 页面序号：{_report_value(context.get('page_index'))} / 共 {_report_value(context.get('page_count'))} 页",
                ]
            )

    lines.extend(["", "## 八、附件"])
    if trace_paths:
        lines.append("### Trace")
        lines.extend(f"- `{_report_path(path)}`" for path in trace_paths)
    if videos:
        lines.append("### Video")
        lines.extend(f"- `{_report_path(path)}`" for path in videos)
    if error_context_paths:
        lines.append("### Error Context")
        lines.extend(f"- `{_report_path(path)}`" for path in error_context_paths)
    if page_snapshot_paths:
        lines.append("### activePage Snapshot")
        lines.extend(f"- `{_report_path(path)}`" for path in page_snapshot_paths)
    if not trace_paths and not videos and not error_context_paths and not page_snapshot_paths:
        lines.append("无额外附件。")

    return redact_sensitive_text("\n".join(lines).strip() + "\n")


def run_playwright_runner(
    *,
    generated_code: str,
    initial_url: str | None,
    case_id: str = "",
    instruction: str = "",
    browser_headless: bool | None = None,
    runtime_env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> RunnerResult:
    """Run generated Playwright Test code with no LLM and no MCP."""

    generated_code = normalize_generated_code_for_runner(generated_code)
    started_at = datetime.now()
    started_monotonic = time.monotonic()
    steps: list[str] = []
    runtime_credentials = _runtime_credentials_for_runner(instruction, runtime_env)
    validation_error = _validate_generated_code(
        generated_code,
        runtime_credentials,
        business_context=instruction,
    )
    if validation_error:
        failure_diagnostics = classify_runner_failure(validation_error)
        failure_steps = [validation_error, *diagnostics_as_step_lines(failure_diagnostics)]
        finished_at = datetime.now()
        summary = "测试未启动：生成的 Playwright Test 代码未通过 Runner 执行前校验。"
        duration_seconds = time.monotonic() - started_monotonic
        report_data: dict[str, object] = {}
        report_markdown = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=None,
            instruction=instruction,
            initial_url=initial_url,
            case_id=case_id,
            generated_code=generated_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=validation_error,
            steps=failure_steps,
            failure_diagnostics=failure_diagnostics,
            status="error",
            report_data_sink=report_data,
        )
        return RunnerResult(
            success=False,
            summary=summary,
            error=validation_error,
            steps=failure_steps,
            failure_diagnostics=failure_diagnostics,
            report_markdown=report_markdown,
            report=AgentRunReport.model_validate(report_data),
            started_at=started_at.isoformat(timespec="milliseconds"),
            finished_at=finished_at.isoformat(timespec="milliseconds"),
            duration_ms=round(duration_seconds * 1000),
        )

    try:
        npx_command = resolve_npx_command()
    except Exception as exc:
        message = f"Runner could not find npx: {exc}"
        summary = f"测试未启动：Runner 无法找到 npx。{exc}"
        finished_at = datetime.now()
        duration_seconds = time.monotonic() - started_monotonic
        report_data = {}
        report_markdown = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=None,
            instruction=instruction,
            initial_url=initial_url,
            case_id=case_id,
            generated_code=generated_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=message,
            steps=[message],
            status="error",
            report_data_sink=report_data,
        )
        return RunnerResult(
            success=False,
            summary=summary,
            error=message,
            steps=[message],
            report_markdown=report_markdown,
            report=AgentRunReport.model_validate(report_data),
            started_at=started_at.isoformat(timespec="milliseconds"),
            finished_at=finished_at.isoformat(timespec="milliseconds"),
            duration_ms=round(duration_seconds * 1000),
        )

    dependency_error = _playwright_dependency_error()
    if dependency_error:
        summary = "测试未启动：Runner 依赖检查未通过，Playwright Test 未开始执行。"
        finished_at = datetime.now()
        duration_seconds = time.monotonic() - started_monotonic
        report_data = {}
        report_markdown = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=None,
            instruction=instruction,
            initial_url=initial_url,
            case_id=case_id,
            generated_code=generated_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=dependency_error,
            steps=[dependency_error],
            status="error",
            report_data_sink=report_data,
        )
        return RunnerResult(
            success=False,
            summary=summary,
            error=dependency_error,
            steps=[dependency_error],
            report_markdown=report_markdown,
            report=AgentRunReport.model_validate(report_data),
            started_at=started_at.isoformat(timespec="milliseconds"),
            finished_at=finished_at.isoformat(timespec="milliseconds"),
            duration_ms=round(duration_seconds * 1000),
        )

    spec_path = _write_generated_spec(generated_code, case_id=case_id)
    spec_filter = spec_path.name
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output_dir = TEST_RESULTS_DIR / f"{timestamp}-{_safe_spec_name(case_id).replace('.spec.ts', '')}"
    output_dir.mkdir(parents=True, exist_ok=True)

    command = [npx_command]
    if _allow_npx_install():
        command.append("--yes")
    command.extend(
        [
            "playwright",
            "test",
            "--config",
            str(PLAYWRIGHT_CONFIG),
            spec_filter,
            "--trace",
            "on",
            "--reporter",
            "line",
            "--output",
            str(output_dir),
        ]
    )
    effective_headless = effective_browser_headless(browser_headless)
    runner_headed = is_truthy(os.getenv("RUNNER_HEADED")) if effective_headless is None else not effective_headless
    if runner_headed:
        command.append("--headed")

    env = os.environ.copy()
    env["CI"] = "true"
    env["npm_config_yes"] = "true"
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"
    env["RUNNER_TEST_DIR"] = str(GENERATED_TEST_DIR)
    env["NODE_PATH"] = os.pathsep.join(
        value
        for value in (str(PROJECT_ROOT / "node_modules"), env.get("NODE_PATH", ""))
        if value
    )
    for key, value in runtime_credentials.items():
        env[key] = value
    if initial_url and not env.get("TEST_BASE_URL"):
        env["TEST_BASE_URL"] = initial_url
    _configure_runner_proxy_env(env, initial_url)
    env["PLAYWRIGHT_EVIDENCE_DIR"] = str(output_dir / "evidence")
    # Resolve once and pass the exact same value to Playwright.  Without this
    # assignment a stale parent-process variable could make the report say
    # "intercept" while the generated helper still used "cancel" (or vice
    # versa).
    runner_print_mode = _effective_runner_print_mode(env)
    env["RUNNER_PRINT_MODE"] = runner_print_mode

    steps.append(f"Runner wrote generated spec to {spec_path}.")
    steps.append(f"Runner output directory: {output_dir}.")
    storage_state = Path(os.getenv("RUNNER_STORAGE_STATE") or DEFAULT_STORAGE_STATE)
    if os.getenv("RUNNER_USE_STORAGE_STATE") == "true" and storage_state.is_file():
        steps.append(f"Runner will reuse Playwright storage state: {storage_state}.")
    elif os.getenv("RUNNER_USE_STORAGE_STATE") == "true":
        steps.append(f"Runner storage state reuse was requested, but the file does not exist: {storage_state}.")
    else:
        steps.append("Runner will start with a clean browser context and will not reuse saved Playwright storage state.")
    if runner_headed:
        if browser_headless is None and force_headed_enabled():
            steps.append("Runner headed mode selected by the Agent-local default because the caller omitted browser_headless.")
        elif browser_headless is None:
            steps.append("Runner headed mode enabled by RUNNER_HEADED=true.")
        else:
            steps.append("Runner headed mode enabled by caller setting.")
    else:
        if browser_headless is None:
            steps.append("Runner uses Playwright Test default headless mode.")
        else:
            steps.append("Runner headless mode enabled by caller setting.")
    if runner_print_mode == "real":
        steps.append(
            "Runner real print mode enabled; Chrome may hand off to the configured system printer."
        )
    elif runner_print_mode == "cancel":
        steps.append("Runner print cancel mode enabled; ticket print preview is cancelled to avoid saving or printing.")
    else:
        steps.append("Runner print interception mode enabled; window.print is captured to avoid Chrome print preview blocking.")
    steps.append(f"Runner effective print mode passed to Playwright: {runner_print_mode}.")
    steps.append("Runner executing Playwright Test without LLM or MCP.")

    try:
        completed = _run_cancellable_subprocess(
            command,
            cwd=PROJECT_ROOT,
            env=env,
            timeout=_runner_timeout_seconds(),
            cancel_event=cancel_event,
        )
    except RunnerCancelledError as exc:
        message = "Runner cancelled by request."
        summary = "测试已停止：Runner 已按请求终止。"
        cancelled_stdout = redact_sensitive_text(exc.stdout)
        cancelled_stderr = redact_sensitive_text(exc.stderr)
        cancelled_steps = [*steps, "Runner cancellation request received; the Playwright process tree was terminated."]
        finished_at = datetime.now()
        duration_seconds = time.monotonic() - started_monotonic
        report_data = {}
        report_markdown = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=None,
            instruction=instruction,
            initial_url=initial_url,
            case_id=case_id,
            spec_path=str(spec_path),
            output_dir=str(output_dir),
            command=command,
            stdout=cancelled_stdout,
            stderr=cancelled_stderr,
            steps=cancelled_steps,
            generated_code=generated_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=message,
            status="cancelled",
            report_data_sink=report_data,
        )
        return RunnerResult(
            success=False,
            summary=summary,
            command=command,
            spec_path=str(spec_path),
            output_dir=str(output_dir),
            stdout=cancelled_stdout,
            stderr=cancelled_stderr,
            steps=cancelled_steps,
            warnings=_extract_page_warnings(cancelled_stdout, cancelled_stderr),
            report_markdown=report_markdown,
            report=AgentRunReport.model_validate(report_data),
            started_at=started_at.isoformat(timespec="milliseconds"),
            finished_at=finished_at.isoformat(timespec="milliseconds"),
            duration_ms=round(duration_seconds * 1000),
            error=message,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = redact_sensitive_text(exc.stdout or "")
        stderr = redact_sensitive_text(exc.stderr or "")
        message = f"Runner timed out after {_runner_timeout_seconds()} seconds."
        summary = f"测试未完成：Runner 超过 {_runner_timeout_seconds()} 秒仍未结束。"
        trace_paths = _collect_files(output_dir, {".zip", ".trace"})
        screenshots = _collect_files(output_dir, {".png", ".jpg", ".jpeg", ".webp"})
        videos = _collect_files(output_dir, {".webm", ".mp4"})
        error_context_paths = _collect_error_context_files(output_dir)
        error_context_texts = _read_error_context_texts(error_context_paths)
        active_page_context_paths = _collect_active_page_context_files(output_dir)
        active_page_contexts = _read_active_page_contexts(active_page_context_paths)
        page_snapshot_paths = _collect_active_page_snapshot_files(output_dir)
        page_snapshot_texts = _read_active_page_snapshot_texts(page_snapshot_paths)
        active_page_context_texts = _active_page_context_texts(active_page_contexts)
        failure_diagnostics = classify_runner_failure(
            message,
            stdout,
            stderr,
            *error_context_texts,
            *page_snapshot_texts,
            *active_page_context_texts,
        )
        page_warnings = _extract_page_warnings(stdout, stderr, *error_context_texts)
        print_interception_events = _extract_print_interception_events(stdout, stderr)
        blocking_conditions = extract_unexpected_blocking_conditions(
            instruction,
            stdout,
            stderr,
            *error_context_texts,
        )
        if blocking_conditions:
            summary = blocking_condition_summary_zh(blocking_conditions[0])
            message = summary
        evidence_steps = [
            f"Runner evidence file: {path}"
            for path in [
                *trace_paths,
                *screenshots,
                *videos,
                *error_context_paths,
                *active_page_context_paths,
                *page_snapshot_paths,
            ]
        ]
        final_steps = [
            *steps,
            summary,
            *[
                "Runner unexpected blocking condition: " + json.dumps(condition, ensure_ascii=False)
                for condition in blocking_conditions
            ],
            *[f"Runner non-blocking page warning: {warning}" for warning in page_warnings],
            *[f"Runner print interception evidence: {event}" for event in print_interception_events],
            *diagnostics_as_step_lines(failure_diagnostics),
            *evidence_steps,
        ]
        finished_at = datetime.now()
        duration_seconds = time.monotonic() - started_monotonic
        report_data = {}
        report_markdown = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=None,
            instruction=instruction,
            initial_url=initial_url,
            case_id=case_id,
            spec_path=str(spec_path),
            output_dir=str(output_dir),
            command=command,
            stdout=stdout,
            stderr=stderr,
            trace_paths=trace_paths,
            screenshots=screenshots,
            videos=videos,
            error_context_paths=error_context_paths,
            active_page_contexts=active_page_contexts,
            page_snapshot_paths=page_snapshot_paths,
            steps=final_steps,
            warnings=page_warnings,
            blocking_conditions=blocking_conditions,
            failure_diagnostics=failure_diagnostics,
            generated_code=generated_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=message,
            status="error",
            report_data_sink=report_data,
        )
        return RunnerResult(
            success=False,
            summary=summary,
            command=command,
            spec_path=str(spec_path),
            output_dir=str(output_dir),
            stdout=stdout,
            stderr=stderr,
            trace_paths=trace_paths,
            screenshots=screenshots,
            videos=videos,
            error_context_paths=error_context_paths,
            error_context_texts=error_context_texts,
            active_page_contexts=active_page_contexts,
            page_snapshot_paths=page_snapshot_paths,
            failure_diagnostics=failure_diagnostics,
            report_markdown=report_markdown,
            report=AgentRunReport.model_validate(report_data),
            started_at=started_at.isoformat(timespec="milliseconds"),
            finished_at=finished_at.isoformat(timespec="milliseconds"),
            duration_ms=round(duration_seconds * 1000),
            steps=final_steps,
            warnings=page_warnings,
            error=message,
        )

    stdout = redact_sensitive_text(completed.stdout or "")
    stderr = redact_sensitive_text(completed.stderr or "")
    page_warnings = _extract_page_warnings(stdout, stderr)
    print_interception_events = _extract_print_interception_events(stdout, stderr)
    success = completed.returncode == 0
    if success:
        summary = _runner_summary(True, completed.returncode)
    else:
        headline = _failure_headline(stdout, stderr)
        summary = _runner_summary(False, completed.returncode, headline)
    trace_paths = _collect_files(output_dir, {".zip", ".trace"})
    screenshots = _collect_files(output_dir, {".png", ".jpg", ".jpeg", ".webp"})
    videos = _collect_files(output_dir, {".webm", ".mp4"})
    error_context_paths = _collect_error_context_files(output_dir)
    error_context_texts = _read_error_context_texts(error_context_paths)
    active_page_context_paths = _collect_active_page_context_files(output_dir)
    active_page_contexts = _read_active_page_contexts(active_page_context_paths)
    page_snapshot_paths = _collect_active_page_snapshot_files(output_dir)
    page_snapshot_texts = _read_active_page_snapshot_texts(page_snapshot_paths)
    active_page_context_texts = _active_page_context_texts(active_page_contexts)
    failure_diagnostics = (
        []
        if success
        else classify_runner_failure(
            stdout,
            stderr,
            *error_context_texts,
            *page_snapshot_texts,
            *active_page_context_texts,
            summary,
        )
    )
    blocking_conditions = (
        []
        if success
        else extract_unexpected_blocking_conditions(
            instruction,
            stdout,
            stderr,
            *error_context_texts,
        )
    )
    if blocking_conditions:
        summary = blocking_condition_summary_zh(blocking_conditions[0])
    steps.append(summary)
    steps.extend(
        "Runner unexpected blocking condition: " + json.dumps(condition, ensure_ascii=False)
        for condition in blocking_conditions
    )
    steps.extend(f"Runner non-blocking page warning: {warning}" for warning in page_warnings)
    steps.extend(f"Runner print interception evidence: {event}" for event in print_interception_events)
    steps.extend(diagnostics_as_step_lines(failure_diagnostics))
    steps.extend(
        f"Runner evidence file: {path}"
        for path in [
            *trace_paths,
            *screenshots,
            *videos,
            *error_context_paths,
            *active_page_context_paths,
            *page_snapshot_paths,
        ]
    )
    finished_at = datetime.now()
    duration_seconds = time.monotonic() - started_monotonic
    report_data = {}
    report_markdown = _build_runner_report(
        success=success,
        summary=summary,
        exit_code=completed.returncode,
        instruction=instruction,
        initial_url=initial_url,
        case_id=case_id,
        spec_path=str(spec_path),
        output_dir=str(output_dir),
        command=command,
        stdout=stdout,
        stderr=stderr,
        trace_paths=trace_paths,
        screenshots=screenshots,
        videos=videos,
        error_context_paths=error_context_paths,
        active_page_contexts=active_page_contexts,
        page_snapshot_paths=page_snapshot_paths,
        steps=steps,
        warnings=page_warnings,
        blocking_conditions=blocking_conditions,
        failure_diagnostics=failure_diagnostics,
        generated_code=generated_code,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration_seconds,
        error=None if success else summary,
        status="passed" if success else "failed",
        report_data_sink=report_data,
    )

    return RunnerResult(
        success=success,
        summary=summary,
        exit_code=completed.returncode,
        command=command,
        spec_path=str(spec_path),
        output_dir=str(output_dir),
        stdout=stdout,
        stderr=stderr,
        trace_paths=trace_paths,
        screenshots=screenshots,
        videos=videos,
        error_context_paths=error_context_paths,
        error_context_texts=error_context_texts,
        active_page_contexts=active_page_contexts,
        page_snapshot_paths=page_snapshot_paths,
        failure_diagnostics=failure_diagnostics,
        report_markdown=report_markdown,
        report=AgentRunReport.model_validate(report_data),
        started_at=started_at.isoformat(timespec="milliseconds"),
        finished_at=finished_at.isoformat(timespec="milliseconds"),
        duration_ms=round(duration_seconds * 1000),
        steps=steps,
        warnings=page_warnings,
        error=None if success else summary,
    )
