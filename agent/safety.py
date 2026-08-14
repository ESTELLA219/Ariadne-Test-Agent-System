"""Small safety helpers for the local POC."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable
from urllib.parse import urlparse


UNSAFE_TOOL_NAMES = {
    "browser_close",
    "browser_run_code",
    "browser_run_code_unsafe",
    "browser_file_upload",
    "browser_upload_file",
    "browser_download",
}

UNSAFE_TOOL_NAME_PARTS = (
    "unsafe",
    "run_code",
    "execute_code",
    "evaluate",
    "file_upload",
    "upload_file",
    "download",
)

DANGEROUS_INTENT_PATTERNS = (
    r"\bbrowser_run_code_unsafe\b",
    r"\b(run|execute)\s+(shell|powershell|cmd|terminal)\b",
    r"\b(cmd\.exe|powershell|bash|zsh|sh)\b",
    r"\b(rm\s+-rf|del\s+/[sq]|format\s+[a-z]:)\b",
    r"\b(open|read|print|cat|show)\s+.*(api[_ -]?key|secret|token|ssh\s+key|password\s+file)\b",
    r"\b(file://|/etc/passwd|/etc/shadow|\.ssh[/\\]|id_rsa|id_ed25519)\b",
    r"\b(upload|download)\s+(file|folder|directory)\b",
)

SECRET_REDACTION_PATTERNS = (
    (
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
        "Bearer <redacted>",
    ),
    (
        re.compile(r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![A-Z0-9.-])", flags=re.I),
        "<redacted-email>",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd)\b\s*[:\uff1a=]\s*([^\s,;]+)"
        ),
        r"\1=<redacted>",
    ),
    (
        re.compile(
            r"(?i)\b(username|user|account|email|mail|phone|mobile)\b\s*[:\uff1a=]\s*([^\s,;]+)"
        ),
        r"\1=<redacted>",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd)\b\s+([^\s,;]+)"
        ),
        r"\1 <redacted>",
    ),
    (
        re.compile(r"(?i)\b(username|user|account|email|mail|phone|mobile)\b\s+([^\s,;]+)"),
        r"\1 <redacted>",
    ),
    (
        re.compile(r"(\u5bc6\u7801|\u53e3\u4ee4)\s*[:\uff1a=]\s*([^\s,;\uff0c\u3002]+)"),
        r"\1=<redacted>",
    ),
    (
        re.compile(r"(\u5bc6\u7801|\u53e3\u4ee4)\s+([^\s,;\uff0c\uff1b\u3002]+)"),
        r"\1 <redacted>",
    ),
    (
        re.compile(r"(\u5bc6\u7801|\u53e3\u4ee4)([A-Za-z0-9!@#$%^&*._~+\-=]+)"),
        r"\1<redacted>",
    ),
    (
        re.compile(
            r"(\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u624b\u673a\u53f7)"
            r"\s*[:\uff1a=]\s*([^\s,;\uff0c\u3002]+)"
        ),
        r"\1=<redacted>",
    ),
)

SENSITIVE_KEY_PARTS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "authorization",
    "cookie",
    "session_token",
)

IDENTIFIER_KEY_PARTS = (
    "username",
    "user",
    "account",
    "email",
    "mail",
    "phone",
    "mobile",
)

ACTION_DSL_TEXT_KEYS = {
    "action_dsl",
    "actiondsl",
    "healed_action_dsl",
    "healedactiondsl",
    "original_action_dsl",
    "originalactiondsl",
}

ACTION_DSL_CREDENTIAL_KEYS = {
    "username",
    "password",
    "captcha",
    "smscode",
    "otp",
    "mfacode",
}

SENSITIVE_LABEL_MARKERS = (
    "api key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "username",
    "user",
    "account",
    "email",
    "mail",
    "phone",
    "mobile",
    "\u5bc6\u7801",
    "\u53e3\u4ee4",
    "\u7528\u6237\u540d",
    "\u7528\u6237",
    "\u8d26\u53f7",
    "\u5e10\u53f7",
    "\u8d26\u6237",
    "\u90ae\u7bb1",
    "\u624b\u673a\u53f7",
)


def is_truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def runtime_flag_enabled(name: str, *, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return is_truthy(value)


def max_permission_mode_enabled() -> bool:
    return runtime_flag_enabled("AGENT_MAX_PERMISSION")


def security_challenges_allowed() -> bool:
    return runtime_flag_enabled("AGENT_ALLOW_SECURITY_CHALLENGES", default=max_permission_mode_enabled())


def _key_has_marker(key: str, markers: tuple[str, ...]) -> bool:
    normalized = str(key).replace("-", "_").lower()
    return any(marker in normalized for marker in markers)


def _text_has_sensitive_label(text: str) -> bool:
    normalized = text.lower()
    return any(marker in normalized for marker in SENSITIVE_LABEL_MARKERS)


def _redact_action_dsl_value(value: Any) -> Any:
    """Redact DSL credential literals without damaging its JSON contract."""

    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, child in value.items():
            normalized = str(key).replace("-", "_").lower().replace("_", "")
            if normalized in ACTION_DSL_CREDENTIAL_KEYS:
                redacted[key] = "<redacted>" if child not in (None, "") else child
            elif normalized.endswith("env"):
                # Environment variable names are bindings, not credential values.
                redacted[key] = child
            else:
                redacted[key] = _redact_action_dsl_value(child)
        return redacted
    if isinstance(value, list):
        return [_redact_action_dsl_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_action_dsl_value(item) for item in value)
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


def _redact_action_dsl_text(value: str) -> str:
    try:
        payload = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return redact_sensitive_text(value)
    if not isinstance(payload, (dict, list)):
        return redact_sensitive_text(value)
    return json.dumps(_redact_action_dsl_value(payload), ensure_ascii=False, indent=2)


def redact_sensitive_data(value: Any, *, sensitive_context: bool = False) -> Any:
    """Redact credentials from structured tool args/results before serialization."""

    if isinstance(value, dict):
        label_text = " ".join(
            str(value.get(key) or "")
            for key in ("name", "target", "label", "placeholder", "element", "description")
        )
        field_is_sensitive = sensitive_context or _text_has_sensitive_label(label_text)
        redacted: dict[Any, Any] = {}
        for key, child in value.items():
            key_text = str(key)
            normalized_key = key_text.replace("-", "_").lower()
            if normalized_key in ACTION_DSL_TEXT_KEYS and isinstance(child, str):
                redacted[key] = _redact_action_dsl_text(child)
            elif _key_has_marker(key_text, SENSITIVE_KEY_PARTS + IDENTIFIER_KEY_PARTS):
                redacted[key] = "<redacted>"
            elif key_text.lower() == "value" and field_is_sensitive:
                redacted[key] = "<redacted>"
            else:
                redacted[key] = redact_sensitive_data(child, sensitive_context=field_is_sensitive)
        return redacted

    if isinstance(value, list):
        return [redact_sensitive_data(item, sensitive_context=sensitive_context) for item in value]

    if isinstance(value, tuple):
        return tuple(redact_sensitive_data(item, sensitive_context=sensitive_context) for item in value)

    if isinstance(value, str):
        return redact_sensitive_text(value)

    return value


def redact_sensitive_text(text: str | None) -> str:
    if not text:
        return ""

    redacted = str(text)
    for pattern, replacement in SECRET_REDACTION_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def safe_json_dumps(value: Any, *, max_length: int = 1200) -> str:
    try:
        structured_redaction = redact_sensitive_data(value)
        text = json.dumps(structured_redaction, ensure_ascii=False, default=str)
    except TypeError:
        text = str(value)

    final_redaction = redact_sensitive_text(text)
    try:
        parsed_final = json.loads(final_redaction)
        nested_dsl_values: list[str] = []

        def collect_nested_dsl(current: Any) -> None:
            if isinstance(current, dict):
                for key, child in current.items():
                    normalized_key = str(key).replace("-", "_").lower()
                    if normalized_key in ACTION_DSL_TEXT_KEYS and isinstance(child, str):
                        nested_dsl_values.append(child)
                    else:
                        collect_nested_dsl(child)
            elif isinstance(current, list):
                for child in current:
                    collect_nested_dsl(child)

        collect_nested_dsl(parsed_final)
        for nested_dsl in nested_dsl_values:
            json.loads(nested_dsl)
        text = final_redaction
    except (TypeError, json.JSONDecodeError):
        # The value was already recursively redacted before serialization.
        # Keep that safe representation when a text regex would damage JSON
        # quoting inside a nested Action DSL contract.
        pass
    if len(text) > max_length:
        return text[: max_length - 3] + "..."
    return text


def is_tool_safe(tool: Any) -> bool:
    name = str(getattr(tool, "name", "")).lower()
    if not name:
        return False
    if name in UNSAFE_TOOL_NAMES:
        return False
    return not any(part in name for part in UNSAFE_TOOL_NAME_PARTS)


def filter_safe_tools(tools: Iterable[Any]) -> list[Any]:
    return [tool for tool in tools if is_tool_safe(tool)]


def validate_initial_url(url: str | None) -> str | None:
    cleaned = (url or "").strip()
    if not cleaned:
        return None

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Initial URL must be a complete address starting with http:// or https://.")
    return cleaned


def validate_user_request(instruction: str, initial_url: str | None) -> None:
    if not instruction or not instruction.strip():
        raise ValueError("Enter a natural-language web operation instruction.")

    combined = f"{instruction}\n{initial_url or ''}"
    for pattern in DANGEROUS_INTENT_PATTERNS:
        if re.search(pattern, combined, flags=re.IGNORECASE):
            raise ValueError(
                "The request contains obviously dangerous intent. This POC only operates web pages through "
                "Playwright MCP and will not run shell commands, read local sensitive files, upload files, or download files."
            )
