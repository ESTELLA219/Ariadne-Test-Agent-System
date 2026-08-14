"""Contracts for authenticated intermediate choice screens.

Some applications keep the login URL and even the login DOM mounted while a
portal, tenant, workspace, or organization chooser is already visible. That is
a valid post-login intermediate state, not evidence that login failed.
"""

from __future__ import annotations

import json
import re


POST_LOGIN_CHOICE_PROMPT_PATTERN = re.compile(
    r"(?:请选择|选择|切换)(?:一个|目标|您的|你的)?\s*"
    r"(?:门户|工作区|工作台|租户|组织|项目|应用|环境|团队)|"
    r"(?:choose|select|switch\s+to)\s+(?:an?\s+|the\s+|your\s+)?"
    r"(?:portal|workspace|workbench|tenant|organization|project|application|environment|team)\b",
    flags=re.I,
)

_SNAPSHOT_CHOICE_ROLES = {
    "button",
    "link",
    "menuitem",
    "option",
    "radio",
    "tab",
    "generic",
    "text",
}
_AUTH_OR_TRANSIENT_LABEL_PATTERN = re.compile(
    r"^(?:login|log\s*in|sign\s*in|登录|登陆|用户名|用户|账号|帐号|密码|"
    r"验证码|加载(?:中|失败)?|loading)$",
    flags=re.I,
)
_STRUCTURED_FAILURE_PREFIX = "AGENT_RUNNER_DIAGNOSTIC:"

BUSINESS_ACTION_MARKERS = (
    "searchandselectresult",
    "searchbylabel",
    "findstablesearchfield",
    "clickmenuitem",
    "expandsidebargroup",
    "clicksidebaritem",
    "clicktablerowaction",
    "未找到可稳定识别的搜索框",
    "could not find a visible table row",
    "target table column(s) not found",
)


def post_login_intermediate_state_visible(text: str) -> bool:
    return bool(post_login_choice_labels(text)) or bool(
        re.search(
            r'"failure_type"\s*:\s*"PORTAL_SELECTION_REQUIRED"',
            text or "",
            flags=re.I,
        )
    )


def post_login_choice_prompt_visible(text: str) -> bool:
    return bool(POST_LOGIN_CHOICE_PROMPT_PATTERN.search(text or ""))


def _snapshot_line_label(line: str) -> tuple[str, str]:
    match = re.match(r"^(?P<indent>\s*)-\s*(?P<role>[A-Za-z][\w-]*)\b(?P<tail>.*)$", line)
    if not match:
        return "", ""
    role = match.group("role").casefold()
    tail = match.group("tail") or ""
    quoted = re.search(r'[\"“](?P<label>[^\"”\n]{1,120})[\"”]', tail)
    if quoted:
        return role, quoted.group("label")
    if ":" not in tail:
        return role, ""
    label = tail.rsplit(":", 1)[-1]
    return role, re.sub(r"\s*\[[^\]]+\]\s*$", "", label).strip()


def _usable_choice_label(label: str) -> str:
    cleaned = re.sub(r"\s+", " ", label or "").strip(" :-\t\"'“”")
    if not cleaned or len(cleaned) > 80:
        return ""
    if post_login_choice_prompt_visible(cleaned) or _AUTH_OR_TRANSIENT_LABEL_PATTERN.search(cleaned):
        return ""
    return cleaned


def _structured_choice_labels(text: str) -> list[str]:
    labels: list[str] = []
    decoder = json.JSONDecoder()
    cursor = 0
    while True:
        marker = (text or "").find(_STRUCTURED_FAILURE_PREFIX, cursor)
        if marker < 0:
            break
        payload_start = marker + len(_STRUCTURED_FAILURE_PREFIX)
        payload = (text or "")[payload_start:].lstrip()
        try:
            value, consumed = decoder.raw_decode(payload)
        except (json.JSONDecodeError, TypeError):
            cursor = payload_start
            continue
        cursor = payload_start + consumed
        if not isinstance(value, dict) or str(value.get("failure_type") or "").upper() != "PORTAL_SELECTION_REQUIRED":
            continue
        for candidate in value.get("candidates") or []:
            if not isinstance(candidate, dict) or candidate.get("visible") is False:
                continue
            label = _usable_choice_label(str(candidate.get("text") or ""))
            if label and label.casefold() not in {item.casefold() for item in labels}:
                labels.append(label)
    return labels


def post_login_choice_labels(text: str) -> list[str]:
    """Return visible chooser options without inventing or ranking a destination.

    The option text is read only from the current structured Runner evidence or
    from accessibility lines immediately following an explicit generic chooser
    prompt.  Callers must still intersect these labels with Requirement/Planner
    intent before clicking one.
    """

    labels = _structured_choice_labels(text)
    lines = (text or "").splitlines()
    prompt_indexes = [
        index
        for index, line in enumerate(lines)
        if _snapshot_line_label(line)[0] and post_login_choice_prompt_visible(line)
    ]
    for prompt_index in prompt_indexes:
        for line in lines[prompt_index + 1 : prompt_index + 25]:
            role, raw_label = _snapshot_line_label(line)
            if not role:
                if line.strip():
                    break
                continue
            if role not in _SNAPSHOT_CHOICE_ROLES:
                if role in {"heading", "main", "navigation", "form", "textbox"}:
                    break
                continue
            label = _usable_choice_label(raw_label)
            if label and label.casefold() not in {item.casefold() for item in labels}:
                labels.append(label)
    return labels


def business_action_started_before_post_login_ready(text: str) -> bool:
    lower = (text or "").lower()
    return any(marker.lower() in lower for marker in BUSINESS_ACTION_MARKERS)


def failed_login_exit_url_assertion(text: str) -> bool:
    lower = (text or "").lower()
    return bool(
        ("not.tohaveurl" in lower or "not tohaveurl" in lower)
        and re.search(r"(?:#/|/)login|login/i|login\|", lower)
    )


def post_login_intermediate_failure(text: str) -> bool:
    if post_login_intermediate_state_visible(text) and failed_login_exit_url_assertion(text):
        return True
    return post_login_intermediate_state_visible(text) and business_action_started_before_post_login_ready(text)


def code_has_login_exit_assertion(code: str) -> bool:
    return bool(
        re.search(
            r"\.not\s*\.toHaveURL\s*\([^;\n]*(?:login|sign[-_]?in)",
            code or "",
            flags=re.I,
        )
    )
