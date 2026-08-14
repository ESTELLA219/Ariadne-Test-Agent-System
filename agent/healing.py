"""P0-Final healing contracts, evidence re-analysis, patching, and terminal outcomes.

This module is deliberately case-local.  It never edits shared Playwright helpers
and does not add a workflow Agent; it turns Runner evidence into the structured
input consumed by the existing Healer stage.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from .action_schema import parse_action_plan_json
from .safety import redact_sensitive_text
from .schemas import (
    BusinessExpectation,
    DslPatch,
    ExplicitTarget,
    HealingActivePage,
    HealingFailure,
    HealingGeneratedArtifacts,
    HealingInput,
    HealingOutcome,
    HealingPlannerContext,
    HealingReexploration,
    HealingRequirement,
    HealingRuntimeEvidence,
    HelperArgsPatch,
    ImmutableExpectationManifest,
    NetworkEvidence,
    RepairAttempt,
    RunnerResult,
    TsPatch,
)


_ACTION_HELPERS: dict[str, str] = {
    "login_with_fields": "loginWithFields",
    "click_menu_item": "clickMenuItem",
    "expand_sidebar_group": "expandSidebarGroup",
    "click_sidebar_item": "clickSidebarItem",
    "click_table_row_action": "clickTableRowAction",
    "click_text": "clickTextAndMaybeSwitchPage",
    "click_pagination_page": "clickPaginationPage",
    "search": "searchByLabel",
    "search_and_select": "searchAndSelectResult",
    "select_option": "selectOptionByLabel",
    "capture_order_number": "captureOrderNumber",
    "expect_page_or_panel_contains": "expectPageOrPanelContains",
    "expect_action_completed": "expectActionCompleted",
    "expect_modal_open": "expectModalOpen",
    "expect_modal_closed": "expectModalClosed",
    "close_modal": "closeModal",
    "return_from_detail": "returnFromDetail",
    "expect_text_not_visible": "expectPageOrPanelNotContains",
}

_ACTION_CODE_MARKERS: dict[str, tuple[str, ...]] = {
    "login_with_fields": ("loginWithFields(",),
    "click_menu_item": ("clickMenuItem(",),
    "expand_sidebar_group": ("expandSidebarGroup(",),
    "click_sidebar_item": ("clickSidebarItem(",),
    "click_table_row_action": ("clickTableRowAction(",),
    "capture_order_number": ("captureOrderNumber(",),
    "expect_modal_open": ("expectModalOpen(",),
    "close_modal": ("closeModal(",),
    "expect_modal_closed": ("expectModalClosed(",),
    "return_from_detail": ("returnFromDetail(",),
    "take_evidence_screenshot": ("takeEvidenceScreenshot(",),
    "fill_field": (".fill(",),
    "search": ("searchByLabel(",),
    "search_and_select": ("searchAndSelectResult(",),
    "select_option": ("selectOptionByLabel(",),
    "fill_rich_text": ("fillRichTextEditor(",),
    "add_todo": ("addTodo(",),
    "complete_todo": ("completeTodo(",),
    "expect_todo_count": ("expectTodoCount(",),
    "click_text": ("clickTextAndMaybeSwitchPage(",),
    "click_pagination_page": ("clickPaginationPage(",),
    "press_key": (".keyboard.press(",),
    "expect_text_visible": ("expectPageOrPanelContains(",),
    "expect_text_not_visible": ("expectPageOrPanelNotContains(",),
    "expect_any_text_visible": ("expectActionCompleted(", "expectPageOrPanelContains("),
    "expect_page_or_panel_contains": ("expectPageOrPanelContains(",),
    "expect_url_contains": (".toHaveURL(",),
    "expect_page_interactive": (".waitForFunction(",),
}

_HELPER_ARG_FIELDS = {
    "preferredRole",
    "preferred_role",
    "scope",
    "exact",
    "acceptedActionNames",
    "accepted_action_names",
    "actionSemantic",
    "action_semantic",
    "columnHint",
    "column_hint",
    "tableHint",
    "table_hint",
}

_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_STATIC_RESOURCE_RE = re.compile(r"\.(?:js|css|png|jpe?g|gif|svg|ico|woff2?|map)(?:\?|$)", re.I)
_AUTH_NETWORK_RE = re.compile(r"/(?:login|auth|token|session|captcha|verify|oauth)(?:[/?#]|$)", re.I)
_STRUCTURED_HUMAN_BLOCKER_FAILURE_TYPES = frozenset(
    {
        "AUTH_STATE_NOT_READY",
        "AUTHENTICATION_BLOCKED",
        "ACCOUNT_LOCKED",
        "CAPTCHA_OR_MFA",
        "CREDENTIALS_INVALID",
        "PERMISSION_DENIED",
        "ENVIRONMENT_UNAVAILABLE",
    }
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _fingerprint(*parts: object) -> str:
    normalized = "\n".join(re.sub(r"\s+", " ", str(part or "")).strip().lower() for part in parts)
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:24]


def _json_action_plan(action_dsl: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        payload = json.loads(action_dsl) if action_dsl.strip() else {}
    except json.JSONDecodeError:
        return {}, []
    if not isinstance(payload, dict):
        return {}, []
    steps = payload.get("steps")
    return payload, [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _unique_values(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    for value in values:
        cleaned = re.sub(r"\s+", " ", str(value or "")).strip(" `\"'“”‘’.,，。:：;；")
        if not cleaned or cleaned in result:
            continue
        result.append(cleaned)
    return result


_REQUIREMENT_EXPECTATION_RE = re.compile(
    r"(?:预期|应当|应该|应为|应是|必须|不得|验证|确认|expected|should|must)"
    r"|(?:expected|should|must)\b",
    flags=re.I,
)
_PROCEDURAL_STEP_RE = re.compile(
    r"^\s*(?:\d+\s*[.、．)]\s*)?(?:步骤|step)\s*\d*\s*[:：]\s*"
    r"(?P<body>.+?)\s*$",
    flags=re.I,
)
_PROCEDURAL_ACTION_RE = re.compile(
    r"(?:^|[，,、;；])\s*(?:点击|单击|展开|打开|进入|选择|搜索|查询|输入|填写|提交|保存|"
    r"创建|新增|编辑|修改|删除|关闭|返回|切换|滚动|拖动|"
    r"(?:click|open|navigate|select|search|fill|submit|save|create|add|edit|update|delete|close|return)\b)",
    flags=re.I,
)
_STRUCTURED_VALUE_RE = re.compile(
    r"(?:状态|结果|金额|数量|接口结果|页面状态|status|result|amount|count|"
    r"api[\s_-]*result)?\s*"
    r"(?:应当|应该|必须|预期|expected|should|must)?\s*"
    r"(?P<relation>变为|为|是|等于|返回|显示|出现|包含|包括|含有|切换到|跳转到|"
    r"become(?:s)?|is|equals?|returns?|shows?|contains?)\s*"
    r"(?:[`\"'“‘])?(?P<value>[^`\"'”’\s,，。；;:：!?！？、()\[\]{}]{1,80})",
    flags=re.I,
)
_STRUCTURED_LABEL_RE = re.compile(
    r"(?:状态|结果|金额|数量|接口结果|页面状态|status|result|amount|count|api[\s_-]*result)",
    flags=re.I,
)
_PRODUCTION_CONTEXT_RE = re.compile(
    r"(?:生成|输出|编写|产物|代码|脚本|文件|generate|output|code|script|artifact)",
    flags=re.I,
)
_PRODUCTION_RESULT_RE = re.compile(
    r"(?:生成|输出|编写).{0,8}(?:结果|产物|文件|代码|脚本)",
    flags=re.I,
)
_ARTIFACT_VALUE_RE = re.compile(
    r"(?:^|\s)(?:https?://|file://|[A-Za-z]:[\\/]|[\\/])|"
    r"\.[A-Za-z0-9]{1,16}$|[{}<>]|=>|::",
    flags=re.I,
)
_RETURN_FROM_DETAIL_REQUIREMENT_RE = re.compile(
    r"(?:\u8fd4\u56de|\u56de\u5230|\u9000\u56de|return(?:s|ed|ing)?|go\s+back)"
    r"\s*(?:\u5230|\u81f3|to)?\s*"
    r"(?:\u5217\u8868(?:\u9875)?|\u4e0a\u4e00\u5c42|\u4e0a\u7ea7|list(?:\s+page)?|previous\s+level|parent\s+(?:page|level))",
    flags=re.I,
)
_RETURN_DESTINATION_RE = re.compile(
    r"(?:\u5217\u8868|\u4e0a\u4e00\u5c42|\u4e0a\u7ea7|list|previous\s+(?:page|level)|parent\s+(?:page|level))",
    flags=re.I,
)
_RELATIVE_PAGINATION_STATE_RE = re.compile(
    r"(?:\u540e\u7eed|\u524d\u4e00|\u4e0a\u4e00|\u4e0b\u4e00|\u5f53\u524d|\u76ee\u6807|\u6307\u5b9a|\u5bf9\u5e94|\u8be5|\u6b64)(?:\u7684)?\u9875(?:\u9762|\u7801)?"
    r"|(?:next|previous|current|target|specified|corresponding)\s+page",
    flags=re.I,
)
_CONDITIONAL_DIAGNOSTIC_RE = re.compile(
    r"(?:\u5982\u679c|\u82e5|\u5982|\u5f53|if\b|when\b)"
    r"[^\u3002\n;]{0,180}"
    r"(?:\u5e94|\u5219|\u9700|should|must|then\b)"
    r"[^\u3002\n;]{0,60}"
    r"(?:\u8bb0\u5f55|\u62a5\u544a|\u5f52\u7c7b|\u6807\u8bb0|\u5224\u5b9a|record|report|classif(?:y|ied|ication)?|mark)"
    r"[^\u3002\n;]{0,40}"
    r"(?:\u4e3a|as|into|to\b)",
    flags=re.I,
)
_NEGATIVE_VISIBILITY_RE = re.compile(
    r"(?:未|没有|并未|从未|不曾|不得|不应|不能|禁止)\s*(?:再|再次)?\s*"
    r"(?:出现|显示|包含|含有|可见|呈现)"
    r"|\b(?:does\s+not|do\s+not|did\s+not|must\s+not|should\s+not|never)\s+"
    r"(?:appear|show|contain|include|display|be\s+visible)\b",
    flags=re.I,
)


def _requirement_clauses(text: str) -> list[str]:
    """Split user text without erasing the boundaries that carry provenance.

    Generation constraints and business assertions are often adjacent lines in
    a platform-generated requirement.  Collapsing whitespace before parsing
    makes a procedural clause inherit the previous clause's assertion verb.
    Keeping line and sentence boundaries lets the structural extractor decide
    from the clause itself, independent of the wording chosen by a platform.
    """

    normalized = re.sub(r"\r\n?", "\n", text or "")
    clauses: list[str] = []
    for fragment in re.split(r"[\n。！？!?；;]+", normalized):
        cleaned = re.sub(r"[ \t\f\v]+", " ", fragment).strip(" -:*#\t")
        if cleaned:
            clauses.append(cleaned)
    return clauses


def _is_artifact_literal(value: str) -> bool:
    """Reject values that are syntactically implementation artifacts.

    This deliberately uses shape (paths, file extensions, code punctuation,
    and environment-style identifiers), not a list of platform phrases.
    """

    candidate = value.strip()
    return bool(
        _ARTIFACT_VALUE_RE.search(candidate)
        or re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", candidate)
    )


def _is_procedural_step_clause(clause: str) -> bool:
    """Return True when quoted words name a control used by a step.

    Platform case definitions often place a prerequisite navigation step and
    its expected result next to the business assertions.  A sentence such as
    ``步骤：点击展开后的显示的“投诉建议”`` describes the menu target; the
    quoted label is not a page-content assertion.  The following ``预期``
    sentence remains eligible for extraction, so explicit business outcomes
    are still protected.
    """

    match = _PROCEDURAL_STEP_RE.match(str(clause or ""))
    if not match:
        return False
    body = re.sub(r"\s+", " ", match.group("body")).strip()
    if not body or re.match(r"(?:验证|确认|检查|断言|assert|expect)\b", body, flags=re.I):
        return False
    return bool(_PROCEDURAL_ACTION_RE.search(body[:160]))


def _is_conditional_diagnostic_clause(clause: str) -> bool:
    """Return True for fallback/reporting guidance, not business assertions.

    Requirements often say what to record when live data or permissions differ
    (for example, report a data-condition difference if a read-only control is
    unavailable).  That is an outcome-classification policy, not a literal page
    assertion that every generated candidate must contain.
    """

    return bool(_CONDITIONAL_DIAGNOSTIC_RE.search(str(clause or "")))


def _candidate_literal_is_structured(
    *,
    clause: str,
    relation: str,
    value: str,
    match_start: int,
) -> bool:
    candidate = value.strip(" `\"'“”‘’.,，。:：;；")
    if len(candidate) < 2 or _is_artifact_literal(candidate):
        return False
    # A value containing an unmatched/open quote is a parser fragment such as
    # ``的“投诉建议`` rather than a business value.  Do not freeze it into the
    # immutable Manifest, because Healer can never prove that fragment on the
    # real page.
    for opening, closing in (("“", "”"), ("‘", "’"), ('"', '"'), ("'", "'"), ("`", "`")):
        if opening in candidate and candidate.count(opening) != candidate.count(closing):
            return False
    if candidate.startswith(("一个", "一项", "一条", "一份", "一段", "可由", "用于", "用来", "以便")):
        return False
    if candidate.startswith(("地", "性", "式", "于")) and relation in {"包含", "包括", "含有"}:
        return False
    if candidate.startswith(("否", "是否", "能否", "可否")) or any(
        marker in candidate for marker in ("是否", "能否", "可否")
    ):
        return False

    relation = relation.casefold()
    prefix = clause[:match_start]
    if relation in {"切换到", "跳转到", "返回", "return", "returns"} and re.fullmatch(
        _RELATIVE_PAGINATION_STATE_RE,
        candidate,
    ):
        # Relative pagination outcomes describe a state transition. They are
        # not literal page text and must not be restored as visible assertions.
        return False
    if relation in {"切换到", "跳转到"} and re.fullmatch(
        r"(?:已|当前|指定|目标|对应|该|此).{0,24}(?:页面|页码|页|列表|区域|结果)",
        candidate,
        flags=re.I,
    ):
        # A deictic destination describes navigation semantics; it is not a
        # literal that must appear on the rendered page.
        return False
    if (
        relation in {"\u8fd4\u56de", "return", "returns"}
        and _RETURN_DESTINATION_RE.search(candidate)
        and not _STRUCTURED_LABEL_RE.search(prefix[-48:])
    ):
        # Navigation instructions are immutable actions, not page text that
        # must appear literally in an assertion.
        return False
    if (
        _PRODUCTION_CONTEXT_RE.search(prefix[-48:])
        and (
            not _STRUCTURED_LABEL_RE.search(prefix[-48:])
            or _PRODUCTION_RESULT_RE.search(prefix[-48:])
        )
    ):
        return False
    if relation in {"为", "是", "is", "become", "becomes", "equals", "equal"}:
        # Bare "作为/是一个..." and similar prose is not a business value.
        # A labelled field, an expectation marker, or a quoted literal is a
        # structured assertion; everything else remains descriptive text.
        if not _STRUCTURED_LABEL_RE.search(prefix[-40:]) and not _REQUIREMENT_EXPECTATION_RE.search(prefix[-40:]):
            return False
        if match_start and re.match(r"[\w\u4e00-\u9fff]", clause[match_start - 1]):
            if not _STRUCTURED_LABEL_RE.search(prefix[-40:]):
                return False

    # Relation words embedded in a compound word (for example, "自包含地")
    # are not assertion operators.  The suffix check is language-agnostic and
    # also prevents question fragments such as "显示控件是否可见".
    if relation in {"包含", "包括", "含有", "contains", "include", "includes"}:
        if match_start and clause[match_start - 1] in {"自", "可"}:
            return False
        if candidate.startswith(("地", "性", "式", "于")):
            return False
    return True


def _is_output_contract_sentence(sentence: str) -> bool:
    """Compatibility hook retained for callers of older healing payloads.

    Whether a sentence is enforceable is now decided by structured value
    extraction.  No platform-specific phrase is treated as a deny-list entry.
    """

    return not bool(_expectation_literals(sentence))


def _expectation_literals(sentence: str) -> list[str]:
    values: list[str] = []
    clauses = _requirement_clauses(sentence) or [sentence]
    for clause in clauses:
        if _is_procedural_step_clause(clause):
            continue
        for quoted_match in re.finditer(
            r"[`\"'“‘]([^`\"'”’\n]{1,120})[`\"'”’]",
            clause,
        ):
            prefix = clause[: quoted_match.start()]
            if not (
                _REQUIREMENT_EXPECTATION_RE.search(clause)
                or re.search(
                    r"(?:变为|为|是|等于|返回|显示|出现|包含|包括|含有|切换到|跳转到)\s*$",
                    prefix,
                    flags=re.I,
                )
            ):
                continue
            if (
                _PRODUCTION_CONTEXT_RE.search(prefix[-48:])
                and not _STRUCTURED_LABEL_RE.search(prefix[-48:])
            ):
                continue
            cleaned = re.sub(r"\s+", " ", quoted_match.group(1)).strip()
            if cleaned and not _is_artifact_literal(cleaned):
                values.append(cleaned)

        for match in _STRUCTURED_VALUE_RE.finditer(clause):
            value = match.group("value")
            if _candidate_literal_is_structured(
                clause=clause,
                relation=match.group("relation"),
                value=value,
                match_start=match.start("relation"),
            ):
                values.append(value)
    generic = {
        "页面",
        "接口",
        "结果",
        "状态",
        "内容",
        "正确",
        "可见",
        "完成",
    }
    return [
        value
        for value in _unique_values(values)
        if value.casefold() not in generic and not _is_artifact_literal(value)
    ]


def _protected_dsl_values(value: Any, *, parent_key: str = "") -> list[str]:
    if isinstance(value, dict):
        values: list[str] = []
        for key, nested in value.items():
            if key in {"action", "timeout", "exact", "operator", "type", "scope"}:
                continue
            values.extend(_protected_dsl_values(nested, parent_key=key))
        return _unique_values(values)
    if isinstance(value, list):
        values: list[str] = []
        for nested in value:
            values.extend(_protected_dsl_values(nested, parent_key=parent_key))
        return _unique_values(values)
    if isinstance(value, (str, int, float)) and parent_key:
        return _unique_values([value])
    return []


def extract_immutable_expectations(
    requirement: str,
    planner_markdown: str,
    action_dsl: str,
) -> list[BusinessExpectation]:
    expectations: list[BusinessExpectation] = []
    seen: set[str] = set()
    # Only the user's requirement (plus explicit DSL business postconditions
    # below) is immutable. Planner prose may describe an observed modal, tab,
    # or page shape, but that presentation assumption is repairable.
    for source, text in (("requirement", requirement),):
        for sentence in _requirement_clauses(text):
            if _is_conditional_diagnostic_clause(sentence):
                continue
            if (
                len(sentence) < 4
                or (
                    not _REQUIREMENT_EXPECTATION_RE.search(sentence)
                    and not _expectation_literals(sentence)
                )
            ):
                continue
            literals = _expectation_literals(sentence)
            negative_literals = _negative_visibility_literals(sentence)
            positive_literals = [value for value in literals if value not in set(negative_literals)]
            expectation_parts: list[tuple[str, list[str]]] = []
            if positive_literals or not negative_literals:
                expectation_parts.append(("business", positive_literals))
            if negative_literals:
                expectation_parts.append(("negative-visibility", negative_literals))
            for kind, protected_values in expectation_parts:
                key = _fingerprint(source, kind, sentence, protected_values)
                if key in seen:
                    continue
                seen.add(key)
                expectations.append(
                    BusinessExpectation(
                        expectationId=f"exp-{key[:12]}",
                        source=source,
                        text=sentence,
                        kind=kind,
                        expected=sentence,
                        protectedValues=protected_values,
                        fingerprint=key,
                    )
                )

    _, steps = _json_action_plan(action_dsl)
    for index, step in enumerate(steps):
        action = str(step.get("action") or "")
        protected: dict[str, Any] = {}
        for key in (
            "postconditionTexts",
            "postconditionFromContext",
            "expectedStatus",
            "expectedAmount",
            "expectedApiResult",
        ):
            if key in step and step.get(key) not in (None, "", []):
                protected[key] = step[key]
        if action == "expect_todo_count" and step.get("count") is not None:
            protected["count"] = step["count"]
        if action == "expect_any_text_visible":
            texts = [str(value) for value in step.get("texts", []) if str(value).strip()]
            completion_markers = ("成功", "完成", "已保存", "已提交", "success", "saved", "completed")
            if texts and any(marker in "\n".join(texts).lower() for marker in completion_markers):
                protected["texts"] = texts
        if not protected:
            continue
        value = {"action": action, **protected}
        key = _fingerprint("dsl", index, _canonical(value))
        if key in seen:
            continue
        seen.add(key)
        expectations.append(
            BusinessExpectation(
                expectationId=f"exp-{key[:12]}",
                source="dsl",
                text=f"DSL action {index}: {action}",
                kind="dsl-postcondition",
                expected=value,
                protectedValues=_protected_dsl_values(value),
                actionIndex=index,
                fingerprint=key,
            )
        )
    return expectations


def extract_explicit_targets(requirement: str, planner_markdown: str, action_dsl: str) -> list[ExplicitTarget]:
    targets: list[ExplicitTarget] = []
    seen: set[str] = set()

    def add(target: ExplicitTarget) -> None:
        key = _canonical(target.model_dump(exclude_none=True))
        if key not in seen:
            seen.add(key)
            targets.append(target)

    for source, text in (("requirement", requirement), ("planner", planner_markdown)):
        if source == "requirement":
            for clause in _requirement_clauses(text):
                if _RETURN_FROM_DETAIL_REQUIREMENT_RE.search(clause):
                    add(
                        ExplicitTarget(
                            targetType="business-action",
                            value="return_from_detail",
                            source="requirement",
                            operator="dsl-action",
                        )
                    )
        for match in re.finditer(r"(?:序号|编号|serial|no\.?)\s*(?:为|=|:|：)?\s*[`\"'“”]?(\d{1,12})", text or "", re.I):
            add(
                ExplicitTarget(
                    targetType="serial",
                    value=match.group(1),
                    source=source,
                    column="序号",
                    operator="equals",
                )
            )
        for match in re.finditer(r"第\s*(\d{1,8})\s*(?:条|行|项|个|记录)", text or "", re.I):
            add(
                ExplicitTarget(
                    targetType="position",
                    value=match.group(1),
                    source=source,
                )
            )
        for match in re.finditer(r"(?:订单号|业务主键|order\s*(?:number|id))\s*(?:为|=|:|：)?\s*[`\"'“”]?([\w-]{4,80})", text or "", re.I):
            add(
                ExplicitTarget(
                    targetType="business-key",
                    value=match.group(1),
                    source=source,
                    column="订单号",
                    operator="equals",
                )
            )
        # Natural-language verbs are intentionally not treated as immutable
        # actions: a word such as "保存" may be a description, a constraint,
        # or a label in an unrelated sentence.  An action is enforceable only
        # when the caller supplies a structured action field, which keeps this
        # parser applicable to arbitrary business vocabularies.
        for match in re.finditer(
            r"(?:business[\s_-]*action|action|业务动作|操作|动作)\s*(?:=|:|：)\s*"
            r"[`\"'“‘](?P<value>[^`\"'”’\n]{1,120})[`\"'”’]",
            text or "",
            flags=re.I,
        ):
            value = match.group("value").strip()
            if value:
                add(ExplicitTarget(targetType="business-action", value=value, source=source))

        # A short, punctuation-free requirement is itself a structured goal
        # (for example, a one-line "查看订单" instruction).  Preserve the
        # existence of an executable action without requiring the generated
        # code to repeat that wording verbatim.  Longer prose remains
        # descriptive unless it supplies an explicit field/target above.
        if source == "requirement":
            for clause in _requirement_clauses(text):
                if (
                    2 <= len(clause) <= 80
                    and not _REQUIREMENT_EXPECTATION_RE.search(clause)
                    and not re.search(
                        r"(?:是否|能否|可否|可见|可用|正常|完整|展示|显示|加载|页面|区域|状态|内容|按钮|控件)$",
                        clause,
                        flags=re.I,
                    )
                    and not re.search(r"[\s:：/\\`#()（）]", clause)
                    and re.fullmatch(r"[\w\u4e00-\u9fff-]+", clause)
                    and not re.search(r"https?://|\.[A-Za-z]{1,16}\b", clause, flags=re.I)
                ):
                    add(
                        ExplicitTarget(
                            targetType="business-action",
                            value=clause,
                            source=source,
                            operator="goal",
                        )
                    )

    _, steps = _json_action_plan(action_dsl)
    for index, step in enumerate(steps):
        if str(step.get("action") or "") != "click_table_row_action":
            continue
        semantic = str(
            step.get("actionSemantic")
            or step.get("action_semantic")
            or ""
        ).strip()
        action_text = str(step.get("actionText") or step.get("action_text") or "").strip()
        accepted = step.get("acceptedActionNames") or step.get("accepted_action_names") or []
        if semantic or action_text or (isinstance(accepted, list) and accepted):
            add(
                ExplicitTarget(
                    targetType="business-action",
                    value=semantic or action_text or str(accepted[0]),
                    source="dsl",
                    operator="semantic" if semantic else "equals",
                    actionIndex=index,
                )
            )
        row_match = step.get("rowMatch")
        if isinstance(row_match, dict):
            match_type = str(row_match.get("type") or "column-value")
            if match_type == "multi-column":
                conditions = row_match.get("conditions")
                if isinstance(conditions, list):
                    for condition in conditions:
                        if isinstance(condition, dict) and condition.get("value") not in (None, ""):
                            add(
                                ExplicitTarget(
                                    targetType="multi-column",
                                    value=str(condition["value"]),
                                    source="dsl",
                                    column=str(condition.get("column") or ""),
                                    operator=str(condition.get("operator") or "equals"),
                                    actionIndex=index,
                                )
                            )
            elif row_match.get("value") not in (None, ""):
                add(
                    ExplicitTarget(
                        targetType=match_type,
                        value=str(row_match["value"]),
                        source="dsl",
                        column=str(row_match.get("column") or ""),
                        operator=str(row_match.get("operator") or "equals"),
                        actionIndex=index,
                    )
                )
            elif match_type == "position" and row_match.get("position") is not None:
                add(
                    ExplicitTarget(
                        targetType="position",
                        value=str(row_match["position"]),
                        source="dsl",
                        actionIndex=index,
                    )
                )
        elif str(step.get("serial") or "").strip():
            add(
                ExplicitTarget(
                    targetType="serial",
                    value=str(step["serial"]).strip(),
                    source="dsl",
                    column="序号",
                    operator="equals",
                    actionIndex=index,
                )
            )
    return targets


def _json_compatible(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, dict):
        return {str(key): _json_compatible(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_compatible(child) for child in value]
    return value


def _requirement_hash_text(requirement: str) -> str:
    return re.sub(r"\s+", " ", requirement or "").strip()


def _requirement_parse_text(requirement: str) -> str:
    normalized = re.sub(r"\r\n?", "\n", requirement or "")
    return re.sub(r"[ \t\f\v]+", " ", normalized).strip()


def build_immutable_expectation_manifest(
    *,
    requirement: str,
    generation_context: Any = None,
    frozen_at: str = "",
) -> ImmutableExpectationManifest:
    """Freeze the original test goal before any recovery output can redefine it."""

    normalized_requirement = _requirement_hash_text(requirement)
    parse_requirement = _requirement_parse_text(requirement)
    context_payload = _json_compatible(generation_context) if generation_context is not None else {}
    context_text = _canonical(context_payload) if context_payload not in ({}, [], None, "") else ""
    expectations = extract_immutable_expectations(parse_requirement, "", "")
    targets = [
        target
        for target in extract_explicit_targets(parse_requirement, "", "")
        if target.source == "requirement"
    ]
    protected_values = _unique_values(
        [
            *[
                value
                for expectation in expectations
                if expectation.kind != "negative-visibility"
                for value in expectation.protected_values
            ],
            *[
                target.value
                for target in targets
                if target.target_type in {"business-key", "serial", "multi-column"}
                and target.value.strip()
            ],
        ]
    )
    required_actions = _unique_values(
        target.value for target in targets if target.target_type == "business-action"
    )
    business_objects = _unique_values(
        [
            *[
                target.value
                for target in targets
                if target.target_type in {"business-key", "serial", "multi-column"}
            ],
            *[
                value
                for expectation in expectations
                if expectation.kind != "negative-visibility"
                for value in expectation.protected_values
            ],
        ]
    )
    return ImmutableExpectationManifest(
        originalRequirementHash=hashlib.sha256(normalized_requirement.encode("utf-8")).hexdigest(),
        generationContextHash=(
            hashlib.sha256(context_text.encode("utf-8")).hexdigest() if context_text else ""
        ),
        businessObjects=business_objects,
        explicitTargets=targets,
        requiredActions=required_actions,
        requiredAssertions=expectations,
        protectedValues=protected_values,
        forbiddenRelaxations=[
            "REMOVE_REQUIRED_ASSERTION",
            "CHANGE_BUSINESS_OBJECT",
            "CHANGE_EXPECTED_STATUS",
            "CHANGE_PROTECTED_VALUE",
            "POSITIONAL_AMBIGUITY_SHORTCUT",
            "UNBOUNDED_WAIT",
        ],
        frozenAt=frozen_at or datetime.now().isoformat(timespec="seconds"),
    )


def _manifest_enforced_expectations(
    manifest: ImmutableExpectationManifest,
    requirement: str,
) -> list[BusinessExpectation]:
    """Return only assertions with executable, structured evidence.

    A persisted manifest may have been created by an older extractor that
    stored procedural prose as ``protectedValues``.  Re-deriving the
    requirement assertions here makes validation forward-compatible and
    prevents those historical false positives from remaining a hard gate.
    """

    safe_manifest = build_immutable_expectation_manifest(requirement=requirement)
    enforced: list[BusinessExpectation] = [
        expectation
        for expectation in safe_manifest.required_assertions
        if expectation.source == "dsl" or bool(expectation.protected_values)
    ]
    enforced.extend(
        expectation
        for expectation in manifest.required_assertions
        if expectation.source == "dsl" or isinstance(expectation.expected, dict)
    )
    seen: set[str] = set()
    result: list[BusinessExpectation] = []
    for expectation in enforced:
        key = expectation.expectation_id or expectation.fingerprint or _canonical(expectation.model_dump())
        if key in seen:
            continue
        seen.add(key)
        result.append(expectation)
    return result


def _manifest_enforced_protected_values(
    manifest: ImmutableExpectationManifest,
    requirement: str,
) -> list[str]:
    safe_manifest = build_immutable_expectation_manifest(requirement=requirement)
    allowed = set(safe_manifest.protected_values)
    for target in manifest.explicit_targets:
        if target.target_type in {"serial", "business-key", "multi-column"}:
            allowed.add(target.value)
    for expectation in manifest.required_assertions:
        if expectation.source == "dsl" or isinstance(expectation.expected, dict):
            allowed.update(expectation.protected_values)
    return _unique_values(value for value in manifest.protected_values if value in allowed)


def _protected_value_preserved(value: str, combined: str) -> bool:
    """Check a protected value across equivalent structured DSL encodings.

    Requirement extraction can preserve a human-written candidate list as one
    protected string (for example ``A、B、C``), while the Action DSL correctly
    emits the same candidates as an array or regex alternatives.  Exact
    substring matching would reject that lossless representation.  Accept the
    structured form only when every non-empty alternative is still present;
    ordinary scalar values continue to require an exact match.
    """

    if not value:
        return True
    if value in combined:
        return True
    alternatives = [
        part.strip(" \t\r\n、,，|/;；")
        for part in re.split(r"\s*(?:[、,，|/;；]|\bor\b|或)\s*", value, flags=re.I)
        if part.strip(" \t\r\n、,，|/;；")
    ]
    return len(alternatives) > 1 and all(part in combined for part in alternatives)


def _is_negative_visibility_expectation(sentence: str) -> bool:
    """Return True when the assertion explicitly forbids visible content."""

    return bool(_NEGATIVE_VISIBILITY_RE.search(str(sentence or "")))


def _negative_visibility_literals(sentence: str) -> list[str]:
    """Extract only literals governed by a negative visibility clause."""

    values: list[str] = []
    fragments = re.split(
        r"\s*(?:，|,|；|;|\b(?:and|while)\b|且|并且|同时|而且)\s*",
        str(sentence or ""),
        flags=re.I,
    )
    for fragment in fragments:
        if _is_negative_visibility_expectation(fragment):
            values.extend(_expectation_literals(fragment))
    return _unique_values(values)


def validate_immutable_manifest(
    manifest: ImmutableExpectationManifest | None,
    *,
    requirement: str,
    candidate_dsl: str,
    candidate_code: str,
) -> str | None:
    if manifest is None:
        return None
    normalized_requirement = _requirement_hash_text(requirement)
    requirement_hash = hashlib.sha256(normalized_requirement.encode("utf-8")).hexdigest()
    if requirement_hash != manifest.original_requirement_hash:
        return "Immutable requirement hash changed after the Harness manifest was frozen."

    executable = re.sub(r"(?m)^\s*//.*$", "", candidate_code or "")
    executable = re.sub(r"/\*.*?\*/", "", executable, flags=re.S)
    combined = re.sub(r"\s+", " ", f"{candidate_dsl}\n{executable}")
    for value in _manifest_enforced_protected_values(manifest, requirement):
        if value and not _protected_value_preserved(value, combined):
            return f"Immutable manifest protected value was removed or changed: {value}"

    _, candidate_steps = _json_action_plan(candidate_dsl)
    negative_steps = [
        step
        for step in candidate_steps
        if str(step.get("action") or "") == "expect_text_not_visible"
    ]
    negative_dsl = json.dumps(negative_steps, ensure_ascii=False)
    for expectation in _manifest_enforced_expectations(manifest, requirement):
        if expectation.kind != "negative-visibility":
            continue
        if any(value and value not in negative_dsl for value in expectation.protected_values):
            return f"Immutable negative expectation was removed or inverted: {expectation.text}"
    for target in manifest.explicit_targets:
        if target.target_type not in {
            "serial",
            "business-key",
            "business-action",
            "multi-column",
        }:
            continue
        dsl_preserved = (
            not candidate_dsl.strip()
            or _explicit_target_preserved(target, candidate_steps)
        )
        code_preserved = (
            not candidate_code.strip()
            or _explicit_target_code_preserved(target, candidate_code)
        )
        if not dsl_preserved or not code_preserved:
            return (
                "Immutable manifest target/action was removed or replaced: "
                f"{target.target_type}={target.value}"
            )

    if _manifest_enforced_expectations(manifest, requirement):
        assertion_markers = (
            "expect(",
            "expect_",
            "expectText",
            "expectAny",
            "expectPage",
            "expectPageOrPanelNotContains",
            "expectedStatus",
            "expectedAmount",
            "expectedApiResult",
            "postcondition",
        )
        if not any(marker in combined for marker in assertion_markers):
            return "Immutable manifest requires a business assertion, but the candidate removed all assertion semantics."
    return None


def _failure_code_location(runner: RunnerResult) -> tuple[str, int]:
    for diagnostic in runner.failure_diagnostics:
        if diagnostic.code_location:
            match = re.search(r"(?P<file>[^\s]+\.spec\.ts):(?P<line>\d+)(?::\d+)?", diagnostic.code_location)
            if match:
                return match.group("file"), int(match.group("line"))
    combined = "\n".join([runner.stderr, runner.stdout, *runner.error_context_texts])
    matches = list(re.finditer(r"(?P<file>[^\s()]+\.spec\.ts):(?P<line>\d+)(?::\d+)?", combined, re.I))
    if matches:
        match = matches[-1]
        return match.group("file"), int(match.group("line"))
    return "", 0


def _failed_action_index(action_dsl: str, code: str, failure_stage: str, failed_line: int) -> int:
    _, steps = _json_action_plan(action_dsl)
    if not steps:
        return -1
    stage = re.sub(r"[^a-z0-9_]+", "", failure_stage.lower())
    guard_match = re.search(
        r"execution[_-]?context[_-]?guard\s*[:/_-]\s*(search|menu|table|business)",
        failure_stage,
        flags=re.I,
    )
    guarded_actions = {
        "search": {"search", "search_and_select"},
        "menu": {"click_menu_item", "expand_sidebar_group", "click_sidebar_item"},
        "table": {"click_table_row_action"},
        "business": set(),
    }.get(guard_match.group(1).lower() if guard_match else "", set())
    stage_actions = {
        "expand_sidebar_group": "expand_sidebar_group",
        "expandsidebargroup": "expand_sidebar_group",
        "click_sidebar_item": "click_sidebar_item",
        "clicksidebaritem": "click_sidebar_item",
        "click_table": "click_table_row_action",
        "clicktablerowaction": "click_table_row_action",
        "table": "click_table_row_action",
        "sidebar": "click_sidebar_item",
        "menu": "click_menu_item",
        "login": "login_with_fields",
        "clicktextandmaybeswitchpage": "click_text",
        "searchandselectresult": "search_and_select",
        "searchbylabel": "search",
        "expectactioncompleted": "expect_any_text_visible",
        "expectpageorpanelcontains": "expect_page_or_panel_contains",
        "expectmodalopen": "expect_modal_open",
        "expectmodalclosed": "expect_modal_closed",
        "returnfromdetail": "return_from_detail",
        "text_assertion": "expect_text_visible",
    }
    requested_action = next((value for marker, value in stage_actions.items() if marker in stage), "")
    occurrences: list[tuple[int, int]] = []
    cursor = 0
    for index, step in enumerate(steps):
        markers = _ACTION_CODE_MARKERS.get(str(step.get("action") or ""), ())
        positions = [code.find(marker, cursor) for marker in markers]
        positions = [position for position in positions if position >= 0]
        position = min(positions) if positions else -1
        if position >= 0:
            cursor = position + 1
            line = code.count("\n", 0, position) + 1
            occurrences.append((index, line))
    if failed_line and guarded_actions and occurrences:
        guarded_candidates = [
            item
            for item in occurrences
            if item[1] >= failed_line and str(steps[item[0]].get("action") or "") in guarded_actions
        ]
        if guarded_candidates:
            return min(guarded_candidates, key=lambda item: item[1] - failed_line)[0]
    if failed_line and occurrences:
        preceding = [item for item in occurrences if item[1] <= failed_line]
        if preceding:
            return min(preceding, key=lambda item: failed_line - item[1])[0]
        return min(occurrences, key=lambda item: abs(failed_line - item[1]))[0]
    if requested_action:
        matches = [index for index, step in enumerate(steps) if step.get("action") == requested_action]
        if len(matches) == 1:
            return matches[0]
    return -1


def _code_snippet(code: str, line: int, *, radius: int = 4) -> str:
    lines = code.splitlines()
    if not lines:
        return ""
    if line <= 0:
        return "\n".join(lines[: min(12, len(lines))])
    start = max(0, line - radius - 1)
    end = min(len(lines), line + radius)
    return "\n".join(f"{index + 1:>4} | {lines[index]}" for index in range(start, end))


def _read_snapshot(path_value: str, *, max_chars: int = 60000) -> str:
    path = Path(path_value)
    try:
        return redact_sensitive_text(path.read_text(encoding="utf-8", errors="replace")[:max_chars])
    except OSError:
        return ""


def _select_active_page_context(runner: RunnerResult, primary: Any) -> dict[str, object]:
    contexts = [dict(item) for item in runner.active_page_contexts if isinstance(item, dict)]
    if not contexts:
        return {}

    diagnostic_url = str(getattr(primary, "current_url", "") or "")
    diagnostic_snapshot = str(getattr(primary, "page_snapshot_path", "") or "")
    diagnostic_screenshot = str(getattr(primary, "screenshot_path", "") or "")

    def score(item: tuple[int, dict[str, object]]) -> tuple[int, int, int]:
        index, context = item
        value = 0
        if diagnostic_url and str(context.get("current_url") or "") == diagnostic_url:
            value += 8
        if diagnostic_snapshot and str(context.get("page_snapshot_path") or "") == diagnostic_snapshot:
            value += 6
        if diagnostic_screenshot and str(context.get("screenshot_path") or "") == diagnostic_screenshot:
            value += 4
        if bool(context.get("is_active")):
            value += 10
        page_index = int(context.get("page_index") or 0)
        return value, page_index, index

    return max(enumerate(contexts), key=score)[1]


def _stable_failure_message(value: str) -> str:
    text = redact_sensitive_text(value or "").lower()
    text = re.sub(r"[a-z]:[\\/][^\r\n:]+", "<path>", text, flags=re.I)
    text = re.sub(r"\b[^\s()]+\.spec\.ts:\d+(?::\d+)?", "<spec-location>", text, flags=re.I)
    text = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|milliseconds?|seconds?)\b", "<duration>", text)
    text = re.sub(r"(?m)^\s*\d+\)\s+.*$", "<candidate>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:1500]


def _network_from_trace(trace_path: str, *, limit: int = 30) -> list[NetworkEvidence]:
    path = Path(trace_path)
    if not path.is_file() or path.suffix.lower() != ".zip":
        return []
    evidence: list[NetworkEvidence] = []
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(path) as archive:
            names = [name for name in archive.namelist() if name.endswith(".network")]
            for name in names:
                text = archive.read(name).decode("utf-8", errors="replace")
                for line in text.splitlines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    snapshot = event.get("snapshot") if isinstance(event, dict) else None
                    if not isinstance(snapshot, dict):
                        continue
                    request = snapshot.get("request") if isinstance(snapshot.get("request"), dict) else {}
                    response = snapshot.get("response") if isinstance(snapshot.get("response"), dict) else {}
                    method = str(request.get("method") or "GET").upper()
                    url = redact_sensitive_text(str(request.get("url") or ""))
                    if not url or (_STATIC_RESOURCE_RE.search(url) and method == "GET"):
                        continue
                    status_raw = response.get("status")
                    status = int(status_raw) if isinstance(status_raw, (int, float)) else None
                    key = f"{method}:{url}:{status}"
                    if key in seen:
                        continue
                    seen.add(key)
                    evidence.append(
                        NetworkEvidence(
                            method=method,
                            url=url[:1000],
                            status=status,
                            resourceType=str(snapshot.get("resourceType") or ""),
                            requestTime=str(snapshot.get("startedDateTime") or ""),
                        )
                    )
                    if len(evidence) >= limit:
                        return evidence
    except (OSError, zipfile.BadZipFile, KeyError):
        return []
    return evidence


def _console_messages(runner: RunnerResult, *, limit: int = 30) -> list[str]:
    messages: list[str] = []
    seen: set[str] = set()
    for line in "\n".join((runner.stdout, runner.stderr)).splitlines():
        cleaned = redact_sensitive_text(re.sub(r"\s+", " ", line).strip())
        lower = cleaned.lower()
        if not cleaned or not any(marker in lower for marker in ("console", "warning", "error", "agent_page_warning")):
            continue
        cleaned = cleaned[:1000]
        if cleaned not in seen:
            seen.add(cleaned)
            messages.append(cleaned)
        if len(messages) >= limit:
            break
    return messages


def reanalyze_active_page(active_page: HealingActivePage) -> HealingReexploration:
    snapshot = active_page.accessibility_snapshot
    lower = snapshot.lower()
    regions: list[str] = []
    region_markers = {
        "sidebar": ("sidebar", "navigation", "menubar", "menuitem"),
        "breadcrumb": ("breadcrumb", "面包屑"),
        "tabbar": ("tablist", "tabpanel", " role=tab", "- tab "),
        "content": ("main", "content", "内容区"),
        "dialog": ("dialog", "对话框"),
        "drawer": ("drawer", "抽屉"),
        "table": ("table", "rowgroup", "columnheader"),
    }
    for region, markers in region_markers.items():
        if any(marker in lower for marker in markers):
            regions.append(region)
    headers = []
    for match in re.finditer(r"(?:columnheader|列标题)\s+[\"']([^\"']{1,80})[\"']", snapshot, re.I):
        value = re.sub(r"\s+", " ", match.group(1)).strip()
        if value and value not in headers:
            headers.append(value)
    target_candidates: list[dict[str, object]] = []
    seen_candidates: set[tuple[str, str]] = set()
    control_pattern = re.compile(
        r'^\s*-\s*(?P<role>searchbox|textbox|button|link|menuitem|treeitem|tab|heading|columnheader)\s+"(?P<name>(?:[^"\\]|\\.){1,160})"',
        flags=re.I | re.M,
    )
    for match in control_pattern.finditer(snapshot):
        role = match.group("role").lower()
        name = re.sub(r"\s+", " ", match.group("name").replace(r'\"', '"')).strip()
        key = (role, name.casefold())
        if not name or key in seen_candidates:
            continue
        seen_candidates.add(key)
        target_candidates.append(
            {
                "role": role,
                "accessibleName": name,
                "visible": True,
                "source": "active-page-accessibility-snapshot",
            }
        )
    aliases = [alias for alias in ("查看", "查看详情", "详情", "退票", "退款", "删除") if alias in snapshot]
    overlay_markers = ("modal", "mask", "overlay", "弹窗", "遮罩", "我知道了", "关闭")
    observations = []
    if active_page.page_count > 1:
        observations.append(f"Runner captured {active_page.page_count} open pages; page index {active_page.page_index} is active.")
    if headers:
        observations.append("Visible table headers were rescanned from the activePage ARIA snapshot.")
    if aliases:
        observations.append("Visible action aliases were rescanned from activePage evidence.")
    if target_candidates:
        observations.append("Visible semantic control candidates were rescanned from activePage evidence.")
    if not snapshot:
        observations.append("No readable activePage snapshot was available; live semantic repair must not be guessed.")
    return HealingReexploration(
        source="runner_active_page_controlled_reanalysis",
        performed=bool(snapshot),
        currentUrl=active_page.url,
        snapshotFingerprint=_fingerprint(snapshot) if snapshot else "",
        regions=regions,
        tableHeaders=headers,
        columnMap={header: index for index, header in enumerate(headers)},
        actionAliases=aliases,
        targetCandidates=target_candidates[:100],
        hasIframe="iframe" in lower,
        hasMultiplePages=active_page.page_count > 1,
        hasOverlay=any(marker in lower for marker in overlay_markers),
        observations=observations,
    )


def build_healing_input(
    *,
    requirement: str,
    planner_markdown: str,
    action_dsl: str,
    playwright_code: str,
    runner: RunnerResult,
    repair_history: Iterable[RepairAttempt | dict[str, Any]] = (),
    live_reexploration_plan: str = "",
    baseline_requirement: HealingRequirement | None = None,
    immutable_manifest: ImmutableExpectationManifest | None = None,
) -> HealingInput:
    primary = runner.failure_diagnostics[0] if runner.failure_diagnostics else None
    failure_type = primary.failure_type if primary else "UNKNOWN"
    failure_stage = primary.failure_stage if primary else "runner"
    failure_message = primary.message if primary else (runner.error or runner.summary or "Runner failed.")
    code_file, failed_line = _failure_code_location(runner)
    failed_index = _failed_action_index(action_dsl, playwright_code, failure_stage, failed_line)
    dsl_payload, steps = _json_action_plan(action_dsl)
    failed_step = steps[failed_index] if 0 <= failed_index < len(steps) else None
    context = _select_active_page_context(runner, primary)
    snapshot_path = str(
        context.get("page_snapshot_path")
        or (primary.page_snapshot_path if primary else "")
        or (runner.page_snapshot_paths[-1] if runner.page_snapshot_paths else "")
    )
    trace_path = runner.trace_paths[-1] if runner.trace_paths else ""
    snapshot = _read_snapshot(snapshot_path)
    active_url = str(context.get("current_url") or (primary.current_url if primary else ""))
    fingerprint = _fingerprint(
        failure_type,
        failure_stage,
        failed_index,
        _canonical(primary.semantic_target) if primary else "",
        active_url,
        _stable_failure_message(failure_message),
    )
    active_page = HealingActivePage(
        url=active_url,
        title=str(context.get("page_title") or (primary.page_title if primary else "")),
        pageIndex=int(context.get("page_index") or 0),
        pageCount=int(context.get("page_count") or len(runner.active_page_contexts) or (1 if active_url else 0)),
        screenshotPath=str(context.get("screenshot_path") or (primary.screenshot_path if primary else "")),
        snapshotPath=snapshot_path,
        accessibilitySnapshot=snapshot,
        tracePath=trace_path,
    )
    run_context = dict(primary.run_context) if primary else {}
    history = [item if isinstance(item, RepairAttempt) else RepairAttempt.model_validate(item) for item in repair_history]
    frozen_manifest = (
        baseline_requirement.immutable_manifest
        if baseline_requirement and baseline_requirement.immutable_manifest is not None
        else immutable_manifest
        or build_immutable_expectation_manifest(requirement=requirement)
    )
    requirement_contract = baseline_requirement or HealingRequirement(
        rawText=requirement,
        immutableExpectations=extract_immutable_expectations(requirement, planner_markdown, action_dsl),
        explicitTargets=[
            *frozen_manifest.explicit_targets,
            *[
                target
                for target in extract_explicit_targets(requirement, planner_markdown, action_dsl)
                if _canonical(target.model_dump(mode="json", by_alias=True, exclude_none=True))
                not in {
                    _canonical(item.model_dump(mode="json", by_alias=True, exclude_none=True))
                    for item in frozen_manifest.explicit_targets
                }
            ],
        ],
        immutableManifest=frozen_manifest,
    )
    healing_input = HealingInput(
        requirement=requirement_contract.model_copy(
            update={
                "raw_text": requirement,
                "immutable_manifest": frozen_manifest,
            }
        ),
        plannerContext=HealingPlannerContext(
            markdownPlan=planner_markdown,
            failedStepIndex=failed_index,
            failedStep=failed_step,
            liveReexplorationPlan=live_reexploration_plan,
        ),
        generatedArtifacts=HealingGeneratedArtifacts(
            dsl=dsl_payload or action_dsl,
            failedDslAction=failed_step,
            playwrightCode=playwright_code,
            failedCodeSnippet=_code_snippet(playwright_code, failed_line),
            codeLocation=f"{code_file}:{failed_line}" if code_file and failed_line else code_file,
        ),
        failure=HealingFailure(
            type=failure_type,
            stage=failure_stage,
            message=redact_sensitive_text(failure_message),
            fingerprint=fingerprint,
            candidates=list(primary.candidates) if primary else [],
        ),
        activePage=active_page,
        runtimeEvidence=HealingRuntimeEvidence(
            networkRequests=_network_from_trace(trace_path),
            consoleMessages=_console_messages(runner),
            pageWarnings=list(runner.warnings),
            runContext=run_context,
        ),
        repairHistory=history,
    )
    reexploration = reanalyze_active_page(active_page)
    if live_reexploration_plan.strip():
        reexploration = reexploration.model_copy(
            update={
                "source": "runner_active_page_and_planner_live_reexploration",
                "observations": [
                    *reexploration.observations,
                    "The existing Planner Explorer was rerun under the Healer controller; its live plan is attached without adding a workflow Agent.",
                ],
            }
        )
    healing_input.reexploration = reexploration
    return healing_input


def build_structured_action_patch(
    *,
    original_step: dict[str, Any],
    repaired_step: dict[str, Any],
    action_index: int,
    failure_fingerprint: str,
    reason: str,
) -> DslPatch | HelperArgsPatch:
    changes = {
        key: value
        for key, value in repaired_step.items()
        if original_step.get(key) != value
    }
    removed = [key for key in original_step if key not in repaired_step]
    for key in removed:
        changes[key] = None
    helper_name = _ACTION_HELPERS.get(str(repaired_step.get("action") or original_step.get("action") or ""), "")
    if changes and set(changes).issubset(_HELPER_ARG_FIELDS) and helper_name:
        return HelperArgsPatch(
            failureFingerprint=failure_fingerprint,
            actionIndex=action_index,
            helperName=helper_name,
            replaceArgs=changes,
            reason=reason,
            expectedEffect="Use evidence-backed semantic helper arguments inside the same business action.",
        )
    return DslPatch(
        failureFingerprint=failure_fingerprint,
        actionIndex=action_index,
        changes=changes,
        reason=reason,
        expectedEffect="Regenerate only the affected action with preserved business intent.",
    )


def build_local_ts_patch(
    original: str,
    candidate: str,
    *,
    failure_fingerprint: str,
    file: str = "generated.spec.ts",
    reason: str,
) -> TsPatch | None:
    before = original.splitlines()
    after = candidate.splitlines()
    if before == after:
        return None
    matcher = SequenceMatcher(a=before, b=after, autojunk=False)
    opcodes = [opcode for opcode in matcher.get_opcodes() if opcode[0] != "equal"]
    if not opcodes:
        return None
    start_before = min(opcode[1] for opcode in opcodes)
    end_before = max(opcode[2] for opcode in opcodes)
    start_after = min(opcode[3] for opcode in opcodes)
    end_after = max(opcode[4] for opcode in opcodes)
    return TsPatch(
        failureFingerprint=failure_fingerprint,
        file=file,
        startLine=start_before + 1,
        endLine=max(start_before + 1, end_before),
        replacement="\n".join(after[start_after:end_after]),
        reason=reason,
        expectedEffect="Repair the failed step and required context without rewriting unrelated test stages.",
    )


def local_ts_patch_is_bounded(patch: TsPatch | None, original: str) -> bool:
    if patch is None:
        return False
    line_count = max(1, len(original.splitlines()))
    touched = patch.end_line - patch.start_line + 1
    return touched <= max(30, int(line_count * 0.35))


def local_ts_patch_matches_failure(
    patch: TsPatch | None,
    code_location: str,
    *,
    margin: int = 8,
) -> bool:
    if patch is None:
        return False
    match = re.search(r":(?P<line>\d+)(?::\d+)?$", code_location or "")
    if not match:
        return False
    failed_line = int(match.group("line"))
    return patch.start_line - margin <= failed_line <= patch.end_line + margin


def healing_patch_fingerprint(values: Iterable[DslPatch | HelperArgsPatch | TsPatch]) -> str:
    normalized: list[dict[str, Any]] = []
    for value in values:
        payload = value.model_dump(mode="json", by_alias=True, exclude_none=True)
        for field in ("failureFingerprint", "reason", "expectedEffect"):
            payload.pop(field, None)
        normalized.append(payload)
    return _fingerprint(_canonical(normalized)) if normalized else ""


def _row_match_preserves_target(step: dict[str, Any], target: ExplicitTarget) -> bool:
    row_match = step.get("rowMatch") or step.get("row_match")
    if target.target_type == "serial":
        if str(step.get("serial") or "").strip() == target.value:
            return True
        if not isinstance(row_match, dict):
            return False
        return (
            str(row_match.get("type") or "") == "column-value"
            and str(row_match.get("column") or "").strip() in {target.column or "序号", "序号"}
            and str(row_match.get("operator") or "equals") == "equals"
            and str(row_match.get("value") or "").strip() == target.value
        )
    if target.target_type == "business-key":
        if not isinstance(row_match, dict):
            return False
        return (
            str(row_match.get("type") or "") in {"business-key", "column-value"}
            and (not target.column or str(row_match.get("column") or "").strip() == target.column)
            and str(row_match.get("operator") or "equals") == target.operator
            and str(row_match.get("value") or "").strip() == target.value
        )
    if target.target_type == "position":
        if str(step.get("row") or "").strip() == target.value:
            return True
        return bool(
            isinstance(row_match, dict)
            and str(row_match.get("type") or "") == "position"
            and str(row_match.get("position") or "").strip() == target.value
        )
    if target.target_type == "multi-column":
        conditions = row_match.get("conditions") if isinstance(row_match, dict) else None
        return bool(
            str(row_match.get("type") or "") == "multi-column"
            and isinstance(conditions, list)
            and any(
                isinstance(condition, dict)
                and (not target.column or str(condition.get("column") or "").strip() == target.column)
                and str(condition.get("operator") or "equals") == target.operator
                and str(condition.get("value") or "").strip() == target.value
                for condition in conditions
            )
        )
    return False


def _business_action_preserved(steps: list[dict[str, Any]], target: ExplicitTarget) -> bool:
    if target.value == "return_from_detail":
        return any(str(step.get("action") or "") == "return_from_detail" for step in steps)
    if target.operator == "goal":
        return any(
            str(step.get("action") or "")
            and not str(step.get("action") or "").startswith("expect_")
            and str(step.get("action") or "")
            not in {"take_evidence_screenshot", "expect_page_interactive"}
            for step in steps
        )

    candidate_indexes = (
        [target.action_index]
        if target.action_index is not None and 0 <= target.action_index < len(steps)
        else range(len(steps))
    )
    if target.operator == "semantic":
        for index in candidate_indexes:
            step = steps[index]
            action = str(step.get("action") or "")
            if action == "click_text" and str(step.get("scopeText") or step.get("scope_text") or "").strip():
                return True
            if action == "click_table_row_action":
                values = [
                    step.get("actionSemantic"),
                    step.get("action_semantic"),
                    step.get("actionText"),
                    step.get("action_text"),
                ]
                if any(str(value or "").strip() for value in values):
                    return True

    aliases = {target.value}
    if target.value in {"查看", "详情", "查看详情"}:
        aliases.update({"查看", "详情", "查看详情", "view-detail"})
    elif target.value == "退票":
        aliases.update({"退票", "申请退票", "确认退票", "refund", "ticket-refund"})
    elif target.value == "退款":
        aliases.update({"退款", "申请退款", "确认退款", "refund"})
    elif target.value == "删除":
        aliases.update({"删除", "确认删除", "delete"})
    elif target.value == "创建":
        aliases.update({"创建", "新建", "新增", "create"})
    for step in steps:
        values = [
            step.get("actionText"),
            step.get("action_text"),
            step.get("actionSemantic"),
            step.get("action_semantic"),
            step.get("text"),
        ]
        accepted = step.get("acceptedActionNames") or step.get("accepted_action_names") or []
        if isinstance(accepted, list):
            values.extend(accepted)
        if any(str(value or "").strip() in aliases for value in values):
            return True
    return False


def _explicit_target_preserved(target: ExplicitTarget, candidate_steps: list[dict[str, Any]]) -> bool:
    if target.target_type == "business-action":
        return _business_action_preserved(candidate_steps, target)
    candidate_indexes = (
        [target.action_index]
        if target.action_index is not None and 0 <= target.action_index < len(candidate_steps)
        else range(len(candidate_steps))
    )
    return any(
        str(candidate_steps[index].get("action") or "") == "click_table_row_action"
        and _row_match_preserves_target(candidate_steps[index], target)
        for index in candidate_indexes
    )


def _explicit_target_code_preserved(target: ExplicitTarget, candidate_code: str) -> bool:
    code = re.sub(r"\s+", " ", candidate_code)
    if target.target_type == "business-action" and target.value == "return_from_detail":
        return bool(re.search(r"\breturnFromDetail\s*\(", code))
    if target.operator == "goal":
        return bool(
            re.search(
                r"\b(?:click|login|select|search|fill|submit|create|delete|open|navigate|press|choose)\w*\s*\(",
                code,
                flags=re.I,
            )
        )
    if target.operator == "semantic":
        return bool(
            re.search(r"(?:clickTextAndMaybeSwitchPage|clickTableRowAction)\s*\(", code)
            and ("scopeText" in code or "actionSemantic" in code or "actionText" in code)
        )
    value = re.escape(target.value)
    if target.target_type == "serial":
        column = re.escape(target.column or "序号")
        return bool(
            re.search(rf"\bserial\s*:\s*['\"]{value}['\"]", code)
            or re.search(
                rf"\bcolumn\s*:\s*['\"]{column}['\"].{{0,240}}"
                rf"\boperator\s*:\s*['\"]equals['\"].{{0,160}}"
                rf"\bvalue\s*:\s*['\"]{value}['\"]",
                code,
            )
        )
    if target.target_type in {"business-key", "multi-column"}:
        column = re.escape(target.column) if target.column else r"[^'\"]+"
        return bool(
            re.search(
                rf"\bcolumn\s*:\s*['\"]{column}['\"].{{0,280}}"
                rf"\bvalue\s*:\s*['\"]{value}['\"]",
                code,
            )
        )
    if target.target_type == "position":
        return bool(
            re.search(rf"\bposition\s*:\s*{value}\b", code)
            or re.search(rf"\brow\s*:\s*{value}\b", code)
        )
    if target.target_type == "business-action":
        aliases = {target.value}
        if target.value in {"查看", "详情", "查看详情"}:
            aliases.update({"查看", "详情", "查看详情", "view-detail"})
        elif target.value in {"退票", "退款"}:
            aliases.update({"退票", "申请退票", "确认退票", "退款", "申请退款", "确认退款", "refund"})
        elif target.value == "删除":
            aliases.update({"删除", "确认删除", "delete"})
        elif target.value == "创建":
            aliases.update({"创建", "新建", "新增", "create"})
        return any(
            re.search(
                rf"(?:actionText|actionSemantic|acceptedActionNames|clickTextAndMaybeSwitchPage|"
                rf"clickButton|clickSidebarItem|getByRole|getByText|getByLabel)"
                rf".{{0,160}}['\"]{re.escape(alias)}['\"]",
                code,
            )
            for alias in aliases
        )
    return True


_VIEW_DETAIL_SEMANTICS = {
    "\u67e5\u770b",
    "\u8be6\u60c5",
    "\u67e5\u770b\u8be6\u60c5",
    "view",
    "detail",
    "details",
    "viewdetail",
    "viewdetails",
}
_GENERIC_VIEW_PRESENTATION_TEXTS = {
    "\u8be6\u60c5",
    "\u67e5\u770b\u8be6\u60c5",
    "\u6d88\u606f\u8be6\u60c5",
    "\u8ba2\u5355\u8be6\u60c5",
    "\u8be6\u7ec6\u4fe1\u606f",
    "detail",
    "details",
    "viewdetail",
    "viewdetails",
    "messagedetail",
    "messagedetails",
    "orderdetail",
    "orderdetails",
}


def _semantic_token(value: Any) -> str:
    return re.sub(r"[^\w]+", "", str(value or "").strip().casefold())


def _step_has_view_detail_semantic(step: dict[str, Any]) -> bool:
    values: list[Any] = [
        step.get("actionSemantic"),
        step.get("action_semantic"),
        step.get("actionText"),
        step.get("action_text"),
        step.get("text"),
    ]
    accepted = step.get("acceptedActionNames") or step.get("accepted_action_names") or []
    if isinstance(accepted, list):
        values.extend(accepted)
    return any(_semantic_token(value) in _VIEW_DETAIL_SEMANTICS for value in values)


def _is_generic_view_presentation_expectation(expectation: BusinessExpectation) -> bool:
    expected = expectation.expected
    if not isinstance(expected, dict) or expected.get("action") != "click_table_row_action":
        return False
    if set(expected) - {"action", "postconditionTexts"}:
        return False
    raw_texts = expected.get("postconditionTexts")
    texts = raw_texts if isinstance(raw_texts, list) else [raw_texts]
    tokens = [_semantic_token(value) for value in texts if str(value or "").strip()]
    return bool(tokens) and all(token in _GENERIC_VIEW_PRESENTATION_TEXTS for token in tokens)


def _original_healing_steps(healing_input: HealingInput) -> list[dict[str, Any]]:
    payload = healing_input.generated_artifacts.dsl
    if isinstance(payload, dict):
        steps = payload.get("steps")
        return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    if isinstance(payload, str):
        return _json_action_plan(payload)[1]
    return []


def _equivalent_scoped_view_strategy(
    healing_input: HealingInput,
    expectation: BusinessExpectation,
    candidate_steps: list[dict[str, Any]],
    candidate_code: str,
) -> bool:
    if not _is_generic_view_presentation_expectation(expectation):
        return False
    action_index = expectation.action_index
    original_steps = _original_healing_steps(healing_input)
    if action_index is None or not (0 <= action_index < len(original_steps)):
        return False
    original_step = original_steps[action_index]
    if (
        str(original_step.get("action") or "") != "click_table_row_action"
        or not _step_has_view_detail_semantic(original_step)
        or not (0 <= action_index < len(candidate_steps))
    ):
        return False

    candidate = candidate_steps[action_index]
    scope_text = str(candidate.get("scopeText") or candidate.get("scope_text") or "").strip()
    if (
        str(candidate.get("action") or "") != "click_text"
        or candidate.get("allowAny") is not True
        or not scope_text
        or not _step_has_view_detail_semantic(candidate)
    ):
        return False
    original_scope = str(original_step.get("tableHint") or original_step.get("table_hint") or "").strip()
    if original_scope and scope_text != original_scope:
        return False

    action_text = str(candidate.get("text") or "").strip()
    return bool(
        "clickTextAndMaybeSwitchPage(" in candidate_code
        and re.search(r"\ballowAny\s*:\s*true\b", candidate_code)
        and action_text in candidate_code
        and scope_text in candidate_code
    )


def validate_immutable_expectations(
    healing_input: HealingInput,
    *,
    candidate_dsl: str,
    candidate_code: str,
) -> str | None:
    manifest_error = validate_immutable_manifest(
        healing_input.requirement.immutable_manifest,
        requirement=healing_input.requirement.raw_text,
        candidate_dsl=candidate_dsl,
        candidate_code=candidate_code,
    )
    if manifest_error:
        return manifest_error
    _, candidate_steps = _json_action_plan(candidate_dsl)
    implementation_equivalent_expectations: set[str] = set()
    for expectation in healing_input.requirement.immutable_expectations:
        if expectation.source == "dsl" and isinstance(expectation.expected, dict):
            expected_index = expectation.action_index
            candidates = (
                [candidate_steps[expected_index]]
                if expected_index is not None and 0 <= expected_index < len(candidate_steps)
                else candidate_steps
            )
            if not any(
                all(step.get(key) == value for key, value in expectation.expected.items())
                for step in candidates
            ):
                if _equivalent_scoped_view_strategy(
                    healing_input,
                    expectation,
                    candidate_steps,
                    candidate_code,
                ):
                    implementation_equivalent_expectations.add(expectation.expectation_id)
                    continue
                return f"Immutable DSL expectation was removed or changed: {expectation.text}"

    executable_code = re.sub(
        r"\btest\s*\(\s*([\"'`]).*?\1\s*,",
        "test(",
        candidate_code,
        count=1,
        flags=re.S,
    )
    executable_code = re.sub(r"(?m)^\s*//.*$", "", executable_code)
    executable_code = re.sub(r"/\*.*?\*/", "", executable_code, flags=re.S)
    executable_code = re.sub(r"\s+", " ", executable_code)
    for expectation in healing_input.requirement.immutable_expectations:
        if expectation.expectation_id in implementation_equivalent_expectations:
            continue
        allowed_values = (
            set(_expectation_literals(expectation.text))
            if expectation.source == "requirement"
            else set(expectation.protected_values)
        )
        for value in expectation.protected_values:
            if value not in allowed_values:
                continue
            if value and not _protected_value_preserved(value, executable_code):
                return f"Immutable expected value was removed or changed: {value} ({expectation.text})"

    for target in healing_input.requirement.explicit_targets:
        # Planner-observed targets guide repair selection, but only the user's
        # requirement and the validated DSL are immutable. A Planner must not
        # turn a serial/business-key request into a locked positional choice.
        if target.source == "planner":
            continue
        if target.target_type not in {"serial", "business-key", "business-action", "position", "multi-column"}:
            continue
        if not _explicit_target_preserved(target, candidate_steps) or not _explicit_target_code_preserved(
            target,
            candidate_code,
        ):
            return f"Explicit business target/action was removed or replaced: {target.target_type}={target.value}"
    return None


def _blocked_reason(text: str) -> tuple[str | None, str, str]:
    lower = text.lower()
    actions = {
        "CAPTCHA_OR_MFA": "请人工完成验证码或多因素认证后继续执行。",
        "ACCOUNT_LOCKED": "请解锁或启用测试账号后继续执行。",
        "CREDENTIALS_INVALID": "请更新有效测试凭据后继续执行。",
        "PASSWORD_CHANGE_REQUIRED": "请人工完成强制密码修改后，从当前用例重新运行。",
        "FACE_VERIFICATION_REQUIRED": "请人工完成人脸验证后，从当前用例继续执行。",
        "PERMISSION_DENIED": "请为测试账号授予所需权限后继续执行。",
    }
    explicit = re.search(
        r"human_blocked:(?P<reason>captcha_or_mfa|account_locked|credentials_invalid|permission_denied)",
        lower,
    )
    if explicit:
        reason = explicit.group("reason").upper()
        return reason, actions[reason], text[:500]

    cases = (
        (
            r"(?:页面|page)[^。；;\n]{0,50}(?:要求|需要|必须|requires?|needs?)[^。；;\n]{0,50}(?:短信验证码|验证码|captcha|mfa|otp|2fa)|"
            r"(?:验证码|captcha)[^。；;\n]{0,40}(?:错误|失效|过期|缺失|必填|无效|无法|invalid|required|expired|missing)|"
            r"(?:mfa|otp|2fa|二次验证|多因素认证)[^。；;\n]{0,40}(?:required|needed|必须|需要|无法自动)",
            "CAPTCHA_OR_MFA",
            actions["CAPTCHA_OR_MFA"],
        ),
        (r"account locked|账号锁定|disabled account|account disabled", "ACCOUNT_LOCKED", actions["ACCOUNT_LOCKED"]),
        (r"invalid password|invalid credentials?|密码失效|密码错误|用户名或密码错误", "CREDENTIALS_INVALID", actions["CREDENTIALS_INVALID"]),
        (
            r"password change required|change password required|must change (?:your )?password|"
            r"首次登录[^。；;\n]{0,40}修改密码|必须修改密码|强制修改密码|密码已过期[^。；;\n]{0,40}修改",
            "PASSWORD_CHANGE_REQUIRED",
            actions["PASSWORD_CHANGE_REQUIRED"],
        ),
        (
            r"face verification|facial verification|facial recognition|人脸验证|人脸识别|刷脸",
            "FACE_VERIFICATION_REQUIRED",
            actions["FACE_VERIFICATION_REQUIRED"],
        ),
        (r"permission denied|forbidden|权限不足|无权限|\b403\b", "PERMISSION_DENIED", actions["PERMISSION_DENIED"]),
        (r"manual approval|人工审批|线下操作", "MANUAL_APPROVAL_REQUIRED", "请完成人工审批或线下步骤后继续执行。"),
        (r"test data|测试数据|data required", "TEST_DATA_REQUIRED", "请提供满足前置条件的测试数据后继续执行。"),
        (r"requirement ambiguous|需求歧义|无法消除的歧义", "REQUIREMENT_AMBIGUOUS", "请澄清冲突或歧义的业务要求后继续执行。"),
        (r"irreversible|不可逆|未授权", "UNAUTHORIZED_IRREVERSIBLE_ACTION", "请明确授权该不可逆业务操作后继续执行。"),
        (r"econnrefused|enotfound|environment unavailable|环境不可访问|502 bad gateway|503 service unavailable", "ENVIRONMENT_UNAVAILABLE", "请恢复测试环境可访问性后继续执行。"),
    )
    for pattern, reason, action in cases:
        if re.search(pattern, lower, flags=re.I):
            return reason, action, text[:500]
    return None, "", ""


def _successful_state_requests(healing_input: HealingInput | None) -> list[NetworkEvidence]:
    if healing_input is None:
        return []
    return [
        item
        for item in healing_input.runtime_evidence.network_requests
        if item.method in _STATE_CHANGING_METHODS
        and item.status is not None
        and 200 <= item.status < 400
        and not _AUTH_NETWORK_RE.search(item.url)
    ]


def _refresh_confirmed(
    healing_input: HealingInput | None,
    state_requests: list[NetworkEvidence],
) -> bool:
    if healing_input is None or not state_requests:
        return False
    context = healing_input.runtime_evidence.run_context
    if any(bool(context.get(key)) for key in ("refreshConfirmed", "pageRefreshed", "apiRefreshed")):
        return True
    action_times = [item.request_time for item in state_requests if item.request_time]
    if not action_times:
        return False
    first_action_time = min(action_times)
    return any(
        item.method in {"GET", "HEAD"}
        and item.status is not None
        and 200 <= item.status < 400
        and bool(item.request_time)
        and item.request_time >= first_action_time
        for item in healing_input.runtime_evidence.network_requests
    )


def _stable_business_targets(healing_input: HealingInput | None) -> list[ExplicitTarget]:
    if healing_input is None:
        return []
    return [
        target
        for target in healing_input.requirement.explicit_targets
        if target.target_type in {"serial", "business-key", "multi-column"}
    ]


def _sut_business_object_id(healing_input: HealingInput | None) -> str:
    if healing_input is None:
        return ""
    business_targets = [
        target
        for target in healing_input.requirement.explicit_targets
        if target.target_type in {"business-key", "multi-column"}
    ]
    if business_targets:
        return ", ".join(
            f"{target.column or target.target_type}={target.value}"
            for target in business_targets
        )
    context = healing_input.runtime_evidence.run_context
    for key in (
        "selectedOrderNumber",
        "createdOrderNumber",
        "orderNumber",
        "selectedBusinessKey",
        "businessKey",
    ):
        value = str(context.get(key) or "").strip()
        if value:
            return f"{key}={value}"
    return ""


def healing_attempt_evidence(healing_input: HealingInput | None) -> dict[str, object]:
    state_requests = _successful_state_requests(healing_input)
    stable_targets = _stable_business_targets(healing_input)
    candidate_steps: list[dict[str, Any]] = []
    if healing_input is not None:
        dsl = healing_input.generated_artifacts.dsl
        if isinstance(dsl, dict) and isinstance(dsl.get("steps"), list):
            candidate_steps = [item for item in dsl["steps"] if isinstance(item, dict)]
        elif isinstance(dsl, str):
            _, candidate_steps = _json_action_plan(dsl)
    target_reverified = bool(
        healing_input
        and healing_input.active_page.url
        and healing_input.reexploration.performed
        and stable_targets
        and all(_explicit_target_preserved(target, candidate_steps) for target in stable_targets)
    )
    return {
        "active_page_url": healing_input.active_page.url if healing_input else "",
        "target_reverified": target_reverified,
        "state_change_confirmed": bool(state_requests),
        "refresh_confirmed": _refresh_confirmed(healing_input, state_requests),
    }


def classify_healing_outcome(
    *,
    runner: RunnerResult,
    healing_input: HealingInput | None,
    repair_history: Iterable[RepairAttempt | dict[str, Any]],
    generated_code: str,
    action_dsl: str,
    report_path: str = "",
    triage: Any = None,
) -> HealingOutcome:
    history = [item if isinstance(item, RepairAttempt) else RepairAttempt.model_validate(item) for item in repair_history]
    expected = [item.text for item in healing_input.requirement.immutable_expectations] if healing_input else []
    if runner.success:
        return HealingOutcome(
            status="PASSED",
            summary="测试经 Runner 验证通过。",
            expected=expected,
            evidence=[path for path in [report_path, *runner.trace_paths, *runner.screenshots] if path],
            playwrightCode=generated_code,
            actionDsl=action_dsl,
            reportPath=report_path or runner.report_path,
            repairCount=len(history),
        )

    failure_parts = [runner.error or "", runner.summary, runner.stdout, runner.stderr, *runner.error_context_texts]
    failure_text = "\n".join(
        re.split(r"(?m)^# Test source\s*$", part or "", maxsplit=1)[0]
        for part in failure_parts
    )
    diagnostic = runner.failure_diagnostics[0] if runner.failure_diagnostics else None
    failure_type = str(diagnostic.failure_type if diagnostic else "").strip().upper()
    # A structured locator/assertion/context failure is stronger evidence than
    # incidental permission words in a snapshot, generated source, or helper
    # log.  Only authentication/environment diagnostics (or an unstructured
    # failure) may be promoted by the textual human-blocker classifier.
    reason, required_action, blocked_evidence = (
        _blocked_reason(failure_text)
        if not failure_type or failure_type in _STRUCTURED_HUMAN_BLOCKER_FAILURE_TYPES
        else (None, "", "")
    )
    is_environment_blocker = bool(getattr(triage, "is_environment_blocker", False))
    if reason or is_environment_blocker:
        resolved_reason = reason or "ENVIRONMENT_UNAVAILABLE"
        return HealingOutcome(
            status="HUMAN_BLOCKED",
            summary="执行被需要人工处理的账号、权限或环境条件阻塞。",
            expected=expected,
            evidence=[blocked_evidence] if blocked_evidence else [],
            reason=resolved_reason,  # type: ignore[arg-type]
            requiredAction=required_action or "请恢复测试环境或账号条件后继续执行。",
            resumeFromStep=(healing_input.planner_context.failed_step_index if healing_input else None),
            actionDsl=action_dsl,
            reportPath=report_path or runner.report_path,
            repairCount=len(history),
        )

    stable_targets = _stable_business_targets(healing_input)
    business_object_id = _sut_business_object_id(healing_input)
    state_requests = _successful_state_requests(healing_input)
    attempt_evidence = healing_attempt_evidence(healing_input)
    same_failure_count = 1
    if healing_input:
        same_failure_count += sum(
            1 for item in history if item.result_fingerprint == healing_input.failure.fingerprint
        )
    repeated_verified_count = sum(
        1
        for item in history
        if item.result_fingerprint == (healing_input.failure.fingerprint if healing_input else "")
        and item.target_reverified
        and item.state_change_confirmed
        and item.refresh_confirmed
    )
    if (
        failure_type == "POSTCONDITION_FAILED"
        and expected
        and stable_targets
        and business_object_id
        and state_requests
        and same_failure_count >= 2
        and repeated_verified_count >= 1
        and healing_input
        and healing_input.active_page.url
        and healing_input.active_page.snapshot_path
        and healing_input.reexploration.performed
        and bool(attempt_evidence["target_reverified"])
        and bool(attempt_evidence["refresh_confirmed"])
    ):
        return HealingOutcome(
            status="SUT_DEFECT",
            summary="关键业务操作已执行并完成合理刷新，但实际结果仍不符合不可变业务预期。",
            expected=expected,
            actual=diagnostic.message if diagnostic else (runner.error or runner.summary),
            businessObjectId=business_object_id,
            actionTime=state_requests[-1].request_time,
            evidence=[
                value
                for value in [
                    healing_input.active_page.screenshot_path,
                    healing_input.active_page.snapshot_path,
                    healing_input.active_page.trace_path,
                    *[f"{item.method} {item.url} -> {item.status}" for item in state_requests[:5]],
                ]
                if value
            ],
            playwrightCode=generated_code,
            actionDsl=action_dsl,
            reportPath=report_path or runner.report_path,
            repairCount=len(history),
        )

    return HealingOutcome(
        status="INTERNAL_AUTOMATION_FAILURE",
        summary="本次没有形成 Runner 验证通过的完整 Playwright TS；系统未发布任何候选代码。",
        expected=expected,
        evidence=[path for path in [report_path or runner.report_path, *runner.trace_paths, *runner.screenshots] if path],
        actionDsl=action_dsl,
        reportPath=report_path or runner.report_path,
        repairCount=len(history),
        maintenanceMessage=redact_sensitive_text(runner.error or runner.summary or "Runner failure was not healed."),
    )


def healing_input_dict(value: HealingInput) -> dict[str, Any]:
    return value.model_dump(mode="json", by_alias=True, exclude_none=True)


def patch_dicts(values: Iterable[DslPatch | HelperArgsPatch | TsPatch]) -> list[dict[str, Any]]:
    return [value.model_dump(mode="json", by_alias=True, exclude_none=True) for value in values]
