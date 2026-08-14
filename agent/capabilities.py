"""Automation capability registry shared by Planner, Generator, and failure triage."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from .safety import redact_sensitive_text, security_challenges_allowed


from .paths import PROJECT_ROOT, RUNTIME_ROOT


CAPABILITY_EVENTS_PATH = RUNTIME_ROOT / "runs" / "capability-gaps.jsonl"

CapabilityStatus = Literal["supported", "unsupported", "environment_blocker"]


@dataclass(frozen=True)
class Capability:
    capability_id: str
    status: CapabilityStatus
    description: str
    actions: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    recommendation: str = ""


CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        capability_id="auth_login",
        status="supported",
        description="Username/password login, including common iframe login forms, fixed-domain email suffixes, retryable login timeout prompts, and authenticated app landmarks.",
        actions=("login_with_fields",),
        keywords=("login", "sign in", "\u767b\u5f55", "\u767b\u9646", "\u8d26\u53f7", "\u5bc6\u7801"),
    ),
    Capability(
        capability_id="text_navigation",
        status="supported",
        description="Click visible text/buttons/links and follow a newly opened tab/page when needed.",
        actions=("click_text",),
        keywords=("click text", "button", "link", "\u70b9\u51fb", "\u6309\u94ae"),
    ),
    Capability(
        capability_id="pagination",
        status="supported",
        description="Click a requested pagination page by semantic page number and verify that it becomes current.",
        actions=("click_pagination_page",),
        keywords=("pagination", "page number", "\u5206\u9875", "\u9875\u7801", "\u7b2c\u51e0\u9875"),
    ),
    Capability(
        capability_id="menu_sidebar",
        status="supported",
        description="Menu, sidebar group, and sidebar item navigation.",
        actions=("click_menu_item", "expand_sidebar_group", "click_sidebar_item"),
        keywords=("menu", "sidebar", "\u83dc\u5355", "\u4fa7\u680f", "\u5de6\u4fa7"),
    ),
    Capability(
        capability_id="table_row_action",
        status="supported",
        description="Click actions inside one logical table/list row using column-value, business-key, multi-column, or explicitly requested visible position matching; fixed-column DOM clones are not separate records.",
        actions=("click_table_row_action",),
        keywords=("table", "row action", "serial", "row text", "\u8868\u683c", "\u5217\u8868", "\u5e8f\u53f7", "\u884c\u6587\u672c", "\u884c", "\u64cd\u4f5c"),
    ),
    Capability(
        capability_id="run_context",
        status="supported",
        description="Capture a created order number and reuse it in later search or table-row actions without relying on list order.",
        actions=("capture_order_number",),
        keywords=("createdOrderNumber", "order number", "订单号", "本次创建", "刚刚创建"),
    ),
    Capability(
        capability_id="modal_dialog",
        status="supported",
        description="Detect, close, and verify modal/dialog/drawer containers, and return from detail views that may render as a full page or new tab.",
        actions=("expect_modal_open", "close_modal", "expect_modal_closed", "return_from_detail"),
        keywords=("modal", "dialog", "drawer", "close modal", "\u5f39\u7a97", "\u5bf9\u8bdd\u6846", "\u62bd\u5c49", "\u5173\u95ed\u7a97\u53e3", "\u5173\u95ed\u5f39\u7a97"),
    ),
    Capability(
        capability_id="field_fill",
        status="supported",
        description="Fill ordinary labeled or placeholder-based form fields.",
        actions=("fill_field",),
        keywords=("input", "textarea", "field", "\u8f93\u5165\u6846", "\u5b57\u6bb5"),
    ),
    Capability(
        capability_id="search",
        status="supported",
        description="Search a stable keyword field, optionally select a named result, and require a verified page/tab/content change before continuing.",
        actions=("search",),
        keywords=("search", "keyword", "query", "搜索", "关键词", "查询"),
    ),
    Capability(
        capability_id="field_select",
        status="supported",
        description="Select an option from labeled native selects, ARIA comboboxes, or common enterprise dropdown widgets.",
        actions=("select_option",),
        keywords=("select", "dropdown", "combobox", "option", "\u4e0b\u62c9", "\u9009\u62e9", "\u9009\u9879"),
    ),
    Capability(
        capability_id="rich_text",
        status="supported",
        description="Fill rich text, contenteditable, and iframe editor bodies.",
        actions=("fill_rich_text",),
        keywords=("rich text", "contenteditable", "iframe editor", "email body", "\u5bcc\u6587\u672c", "\u6b63\u6587", "\u90ae\u4ef6\u6b63\u6587"),
    ),
    Capability(
        capability_id="assertion",
        status="supported",
        description="Assert positive or negative visible text, page/panel detail content, URL fragments, or generic action completion for save/submit-style outcomes.",
        actions=("expect_text_visible", "expect_text_not_visible", "expect_any_text_visible", "expect_page_or_panel_contains", "expect_url_contains", "expect_page_interactive"),
        keywords=("assert", "visible", "toast", "url", "details", "\u65ad\u8a00", "\u53ef\u89c1", "\u63d0\u793a", "\u8be6\u60c5", "\u4fdd\u5b58\u6210\u529f", "\u5df2\u4fdd\u5b58"),
    ),
    Capability(
        capability_id="evidence",
        status="supported",
        description="Capture named evidence screenshots.",
        actions=("take_evidence_screenshot",),
        keywords=("screenshot", "evidence", "\u622a\u56fe", "\u8bc1\u636e"),
    ),
    Capability(
        capability_id="datepicker",
        status="unsupported",
        description="Complex calendar/date picker interactions are not yet modeled as reusable DSL.",
        keywords=("datepicker", "calendar", "\u65e5\u671f", "\u65e5\u5386", "\u65f6\u95f4\u9009\u62e9"),
        recommendation="Add date_picker/select_date DSL and helper before promising automated execution.",
    ),
    Capability(
        capability_id="file_transfer",
        status="environment_blocker",
        description="Upload/download actions are blocked by Runner safety policy.",
        keywords=("upload", "download", "file chooser", "\u4e0a\u4f20", "\u4e0b\u8f7d", "\u9644\u4ef6"),
        recommendation="Treat as a blocked capability unless product policy explicitly allows file transfer automation.",
    ),
    Capability(
        capability_id="drag_drop",
        status="unsupported",
        description="Drag/drop gestures are not yet modeled as reusable DSL.",
        keywords=("drag", "drop", "\u62d6\u62fd"),
        recommendation="Add drag_drop DSL/helper with strict target safeguards before automated execution.",
    ),
    Capability(
        capability_id="canvas_visual",
        status="unsupported",
        description="Canvas or non-text visual targeting cannot be reproduced by current text/helper actions.",
        keywords=("canvas", "visual target", "\u753b\u5e03", "\u89c6\u89c9"),
        recommendation="Add a domain-specific visual helper or require a test id/API contract.",
    ),
    Capability(
        capability_id="shadow_dom",
        status="unsupported",
        description="Shadow DOM-specific traversal is not yet modeled as reusable DSL.",
        keywords=("shadow dom", "shadowroot", "shadow root"),
        recommendation="Add shadow_dom scoped helper support before automated execution.",
    ),
    Capability(
        capability_id="captcha_mfa",
        status="environment_blocker",
        description="Dynamic CAPTCHA, slider verification, SMS, and MFA are external human/security barriers. Fixed, user-provided test captcha values belong to auth_login.",
        keywords=("captcha", "mfa", "sms", "slider", "\u9a8c\u8bc1\u7801", "\u6ed1\u5757", "\u77ed\u4fe1", "\u4e8c\u6b21\u9a8c\u8bc1", "\u98ce\u63a7"),
        recommendation="Refresh auth state or require human intervention; do not let Generator invent automation.",
    ),
)


SECTION_HEADING_PATTERN = re.compile(r"(?m)^\s*(?:#{1,6}\s*|\d+\.\s+)(?P<title>.+?)\s*$")
RELEVANT_SECTION_MARKERS = (
    "test goal",
    "generator-compatible action outline",
    "automation capability gaps",
    "\u6d4b\u8bd5\u76ee\u6807",
    "\u53ef\u6267\u884c\u8ba1\u5212",
    "\u81ea\u52a8\u5316\u80fd\u529b\u7f3a\u53e3",
)


def _capability_relevant_text(plan_markdown: str) -> str:
    sections: list[tuple[str, int, int]] = []
    matches = list(SECTION_HEADING_PATTERN.finditer(plan_markdown))
    for index, match in enumerate(matches):
        title = re.sub(r"[^a-zA-Z -]+", "", match.group("title")).strip().lower()
        if not title:
            continue
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(plan_markdown)
        sections.append((title, start, end))

    relevant_chunks = [
        plan_markdown[start:end]
        for title, start, end in sections
        if any(marker in title for marker in RELEVANT_SECTION_MARKERS)
    ]
    if relevant_chunks:
        return "\n".join(relevant_chunks)
    return plan_markdown


def _has_nonconditional_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    for line in text.splitlines():
        lower = line.lower()
        if not _line_mentions_keywords(lower, keywords):
            continue
        if _line_is_non_requirement(lower):
            continue
        return True
    return False


def _line_mentions_keywords(line: str, keywords: tuple[str, ...]) -> bool:
    return any(keyword.lower() in line for keyword in keywords)


def _line_is_non_requirement(line: str) -> bool:
    conditional_markers = (
        "if ",
        "when ",
        "unless ",
        "trigger",
        "blocked",
        "possible",
        "potential",
        "may ",
        "might ",
        "could ",
        "unknown",
        "unconfirmed",
        "\u5982\u679c",
        "\u5982",
        "\u82e5",
        "\u5047\u5982",
        "\u89e6\u53d1",
        "\u540e\u7eed",
        "\u5219",
        "\u53ef\u80fd",
        "\u5c1a\u672a\u89c2\u5bdf",
        "\u6682\u65e0\u6cd5\u786e\u8ba4",
        "\u9700\u786e\u8ba4",
        "\u4eba\u5de5",
        "\u4e2d\u6b62",
    )
    negation_markers = (
        "not require",
        "does not require",
        "do not require",
        "not needed",
        "not used",
        "no need",
        "without",
        "not rely",
        "\u672a\u53d1\u73b0",
        "\u4e0d\u9700\u8981",
        "\u65e0\u9700",
        "\u65e0\u987b",
        "\u4e0d\u4f9d\u8d56",
        "\u6ca1\u6709",
        "\u5c1a\u672a",
        "\u4e0d\u4f1a",
        "\u4e0d\u6d89\u53ca",
        "\u4e0d\u4e0a\u4f20",
        "\u4e0d\u4e0b\u8f7d",
        "\u975e\u5fc5\u987b",
    )
    return any(marker in line for marker in (*conditional_markers, *negation_markers))


def _fixed_security_code_configured(line: str) -> bool:
    requires_sms = any(marker in line for marker in ("sms", "短信"))
    requires_mfa = any(marker in line for marker in ("otp", "mfa", "二次验证", "动态口令", "2fa"))
    if requires_sms and not os.getenv("TEST_SMS_CODE", "").strip():
        return False
    if requires_mfa and not (os.getenv("TEST_OTP", "").strip() or os.getenv("TEST_MFA_CODE", "").strip()):
        return False
    if requires_sms or requires_mfa:
        return True
    return bool(os.getenv("TEST_CAPTCHA", "").strip())


def _captcha_line_is_blocking(
    line: str,
    keywords: tuple[str, ...],
    *,
    allow_security_challenges: bool | None = None,
) -> bool:
    if not _line_mentions_keywords(line, keywords):
        return False

    if allow_security_challenges is None:
        allow_security_challenges = security_challenges_allowed()
    if allow_security_challenges or _fixed_security_code_configured(line):
        return False

    fixed_value_patterns = (
        r"(?:captcha|verification code|code)\s*(?:is|=|:)\s*[`\"'\u201c\u201d]?[a-z0-9]{1,12}",
        r"(?:\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801)\s*(?:\u662f|\u4e3a|=|:|\uff1a)?\s*[`\"'\u201c\u201d]?[a-z0-9]{1,12}",
        r"(?:\u8f93\u5165|\u586b\u5199|\u4f7f\u7528).{0,12}(?:\u56fa\u5b9a)?(?:\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801).{0,12}[`\"'\u201c\u201d]?[a-z0-9]{1,12}",
        r"(?:\u56fa\u5b9a|\u63d0\u4f9b|\u660e\u786e\u63d0\u4f9b).{0,12}(?:\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801).{0,12}[`\"'\u201c\u201d]?[a-z0-9]{1,12}",
    )
    has_fixed_test_value = any(re.search(pattern, line) for pattern in fixed_value_patterns)

    non_blocking_markers = (
        "if ",
        "when ",
        "unless ",
        "potential",
        "risk",
        "not ",
        "\u5982\u679c",
        "\u82e5",
        "\u540e\u7eed",
        "\u5219",
        "\u6f5c\u5728",
        "\u98ce\u9669",
        "\u53ef\u80fd",
        "\u672a\u53d1\u73b0",
        "\u4e0d\u9700\u8981",
        "\u65e0\u9700",
        "\u65e0\u987b",
        "\u4e0d\u4f9d\u8d56",
        "\u6ca1\u6709",
        "\u4e0d\u4f1a",
        "\u4e0d\u6d89\u53ca",
        "\u4e0d\u662f",
        "\u4e0d\u5c5e\u4e8e",
    )
    if any(marker in line for marker in non_blocking_markers):
        return False

    hard_human_security_markers = (
        "mfa",
        "sms",
        "slider",
        "anti-automation",
        "\u6ed1\u5757",
        "\u77ed\u4fe1",
        "\u4e8c\u6b21\u9a8c\u8bc1",
        "\u4eba\u8138",
        "\u626b\u7801",
        "\u98ce\u63a7",
    )
    if any(marker in line for marker in hard_human_security_markers):
        return True

    solved_markers = (
        "captcha:",
        "captcha value",
        "provided captcha",
        "\u586b\u5199\u9a8c\u8bc1\u7801",
        "\u9a8c\u8bc1\u7801\uff1a",
        "\u9a8c\u8bc1\u7801:",
        "\u9a8c\u8bc1\u7801\u503c",
        "\u56fa\u5b9a\u8f93\u5165",
        "\u56fa\u5b9a\u503c",
        "\u63d0\u4f9b\u9a8c\u8bc1\u7801",
        "\u660e\u786e\u63d0\u4f9b",
        "\u53ef\u81ea\u52a8\u586b\u5199",
        "\u4f7f\u7528\u8be5\u503c\u540e\u53ef\u8fdb\u5165",
    )
    if has_fixed_test_value or any(marker in line for marker in solved_markers):
        return False

    blocking_markers = (
        "mfa",
        "sms",
        "slider",
        "unpredictable",
        "manual",
        "human",
        "blocked",
        "captcha_mfa",
        "anti-automation",
        "\u6ed1\u5757",
        "\u77ed\u4fe1",
        "\u4e8c\u6b21\u9a8c\u8bc1",
        "\u98ce\u63a7",
        "\u4eba\u5de5",
        "\u4e0d\u53ef\u9884\u6d4b",
        "\u65e0\u6cd5\u81ea\u52a8",
        "\u4e0d\u80fd\u81ea\u52a8",
        "\u672a\u63d0\u4f9b",
        "\u968f\u673a",
        "\u52a8\u6001\u9a8c\u8bc1\u7801",
        "\u5b89\u5168\u6821\u9a8c",
        "\u673a\u5668\u4eba\u6821\u9a8c",
        "\u963b\u585e",
    )
    return any(marker in line for marker in blocking_markers)


def _has_blocking_capability_keyword(
    text: str,
    capability: Capability,
    *,
    allow_security_challenges: bool | None = None,
) -> bool:
    markers = (*capability.keywords, *capability.actions)
    for line in text.splitlines():
        lower = line.lower()
        if capability.capability_id == "captcha_mfa":
            if _captcha_line_is_blocking(
                lower,
                markers,
                allow_security_challenges=allow_security_challenges,
            ):
                return True
            continue
        if not _line_mentions_keywords(lower, markers):
            continue
        if _line_is_non_requirement(lower):
            continue
        return True
    return False


def supported_action_names() -> list[str]:
    actions: list[str] = []
    for capability in CAPABILITIES:
        if capability.status == "supported":
            actions.extend(capability.actions)
    return sorted(dict.fromkeys(actions))


def capability_contract_markdown() -> str:
    lines = ["Capability Registry:"]
    for capability in CAPABILITIES:
        status = capability.status.replace("_", " ")
        actions = ", ".join(capability.actions) if capability.actions else "no DSL action"
        lines.append(f"- {capability.capability_id}: {status}; actions: {actions}; {capability.description}")
    return "\n".join(lines)


def analyze_plan_capabilities(
    plan_markdown: str,
    *,
    allow_security_challenges: bool | None = None,
) -> dict[str, list[str]]:
    text = _capability_relevant_text(plan_markdown).lower()
    result = {
        "supported": [],
        "unsupported": [],
        "environment_blockers": [],
        "recommendations": [],
    }
    for capability in CAPABILITIES:
        markers = (*capability.keywords, *capability.actions)
        matched = (
            _has_nonconditional_keyword(text, markers)
            if capability.status == "supported"
            else _has_blocking_capability_keyword(
                text,
                capability,
                allow_security_challenges=allow_security_challenges,
            )
        )
        if not matched:
            continue
        if capability.status == "supported":
            result["supported"].append(capability.capability_id)
        elif capability.status == "environment_blocker":
            result["environment_blockers"].append(capability.capability_id)
            if capability.recommendation:
                result["recommendations"].append(f"{capability.capability_id}: {capability.recommendation}")
        else:
            result["unsupported"].append(capability.capability_id)
            if capability.recommendation:
                result["recommendations"].append(f"{capability.capability_id}: {capability.recommendation}")
    return {key: list(dict.fromkeys(values)) for key, values in result.items()}


def capability_analysis_markdown(
    plan_markdown: str,
    *,
    allow_security_challenges: bool | None = None,
) -> str:
    analysis = analyze_plan_capabilities(plan_markdown, allow_security_challenges=allow_security_challenges)
    lines = ["Capability analysis for this plan:"]
    for key in ("supported", "unsupported", "environment_blockers", "recommendations"):
        values = analysis[key]
        lines.append(f"- {key}: {', '.join(values) if values else 'none'}")
    return "\n".join(lines)


def has_blocking_capability_gap(plan_markdown: str) -> bool:
    analysis = analyze_plan_capabilities(plan_markdown)
    return bool(analysis["unsupported"] or analysis["environment_blockers"])


def record_capability_gap_event(
    *,
    source: str,
    category: str,
    summary: str,
    instruction: str,
    initial_url: str,
    run_dir: str = "",
    plan_markdown: str = "",
    action_dsl: str = "",
    evidence: list[str] | None = None,
) -> None:
    CAPABILITY_EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    analysis = analyze_plan_capabilities(plan_markdown)
    event = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source": source,
        "category": category,
        "summary": redact_sensitive_text(summary),
        "instruction": redact_sensitive_text(instruction),
        "initial_url": initial_url,
        "run_dir": run_dir,
        "capability_analysis": analysis,
        "action_dsl": redact_sensitive_text(action_dsl),
        "evidence": [redact_sensitive_text(item) for item in (evidence or [])],
    }
    with CAPABILITY_EVENTS_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
