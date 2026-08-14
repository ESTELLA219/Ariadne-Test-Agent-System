"""Parsing and normalization helpers for the Action DSL."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import ValidationError

from .action_models import (
    ActionPlan,
    BusinessKeyRowMatch,
    CaptureOrderNumber,
    ClickMenuItem,
    ClickPaginationPage,
    ClickSidebarItem,
    ClickTableRowAction,
    ColumnValueRowMatch,
    ClickText,
    ExpandSidebarGroup,
    ExpectAnyTextVisible,
    ExpectPageOrPanelContains,
    ExpectTextVisible,
    ExpectTextNotVisible,
    FillField,
    MultiColumnRowMatch,
    Search,
    SearchAndSelect,
)
from .business_data_contract import is_concrete_business_value


JSON_BLOCK_PATTERN = re.compile(r"```(?:json)?\s*(.*?)```", flags=re.S | re.I)


class FinalDslValidationError(ValueError):
    """A final DSL is unsafe to render or execute."""


_CONTEXT_PRODUCER_SOURCE_TYPES = {
    "network-response",
    "page-result",
    "table-delta",
    "receipt",
    "explicit-dom",
}

_UNRESOLVED_ASSERTION_LITERAL = re.compile(
    r"^(?:"
    r"(?:known|expected|actual|sample|target|specific|some|your|the)[A-Z][A-Za-z0-9]*(?:Text|Value|Name|Id|ID|Code|Number|Title|Message|Record)"
    r"|(?:known|expected|actual|sample|target|specific|some|your|the)_(?:[a-z0-9]+_)*(?:text|value|name|id|code|number|title|message|record)"
    r"|(?:placeholder|todo|tbd)"
    r")$",
    flags=re.I,
)


def _unresolved_assertion_literal(value: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return False
    if re.search(r"\{\{[^{}]+\}\}|\$\{[^{}]+\}|<[^<>]+>", cleaned):
        return True
    return bool(_UNRESOLVED_ASSERTION_LITERAL.fullmatch(cleaned))


def validate_final_action_plan(plan: ActionPlan) -> list[str]:
    """Single non-bypassable validation for every DSL entering Codegen.

    This deliberately validates the data-flow contract rather than labels.  A
    context consumer may not cause the system to invent a label-only producer.
    """

    issues: list[str] = []
    consumers: set[str] = set()
    for step in plan.steps:
        if isinstance(step, Search) and step.value_from_context:
            consumers.add(step.value_from_context)
        elif isinstance(step, ClickTableRowAction):
            if step.row_text_from_context:
                consumers.add(step.row_text_from_context)
            if isinstance(step.row_match, (ColumnValueRowMatch, BusinessKeyRowMatch)):
                if step.row_match.value_from_context:
                    consumers.add(step.row_match.value_from_context)
            elif isinstance(step.row_match, MultiColumnRowMatch):
                consumers.update(
                    condition.value_from_context
                    for condition in step.row_match.conditions
                    if condition.value_from_context
                )
            consumers.update(value for value in step.postcondition_from_context if value)

    for index, step in enumerate(plan.steps, start=1):
        if isinstance(step, (FillField, Search, SearchAndSelect)) and step.value_source == "planner-observed":
            prefix = f"{step.action} at DSL step {index}"
            if not is_concrete_business_value(step.value):
                issues.append(
                    f"{prefix}: planner-observed value must be a concrete non-empty business value. "
                    "TEST_DATA_REQUIRED when Planner did not observe one."
                )
            if not (step.evidence_ref or "").strip():
                issues.append(f"{prefix}: planner-observed value requires evidenceRef.")

        assertion_values: list[str] = []
        if isinstance(step, ExpectTextVisible):
            assertion_values = [step.text]
        elif isinstance(step, (ExpectTextNotVisible, ExpectAnyTextVisible, ExpectPageOrPanelContains)):
            assertion_values = list(step.texts)
        for value in assertion_values:
            if not _unresolved_assertion_literal(value):
                continue
            issues.append(
                f"{step.action} at DSL step {index}: unresolved placeholder {value!r}; "
                "replace it with a concrete observed value or context-backed test data. "
                "TEST_DATA_REQUIRED when no reliable value is available."
            )

    for index, step in enumerate(plan.steps, start=1):
        if not isinstance(step, CaptureOrderNumber):
            continue
        prefix = f"capture_order_number at DSL step {index}"
        if not step.context_key.strip():
            issues.append(f"{prefix}: contextKey is required.")
        if step.context_key not in consumers:
            issues.append(f"{prefix}: required context {step.context_key!r} has no real consumer.")
        if step.source_type not in _CONTEXT_PRODUCER_SOURCE_TYPES:
            issues.append(f"{prefix}: sourceType must be one of {sorted(_CONTEXT_PRODUCER_SOURCE_TYPES)}.")
        if not (step.source_ref or "").strip():
            issues.append(f"{prefix}: sourceRef is required.")
        if not (step.evidence_ref or "").strip():
            issues.append(f"{prefix}: evidenceRef is required.")
    return issues


def ensure_final_action_plan_valid(plan: ActionPlan) -> None:
    issues = validate_final_action_plan(plan)
    if issues:
        raise FinalDslValidationError("FINAL_DSL_VALIDATION_REJECTED: " + " ".join(issues))


def extract_json_candidate(text: str) -> str:
    """Extract the most likely JSON payload from an LLM response."""

    stripped = text.strip()
    block = JSON_BLOCK_PATTERN.search(stripped)
    if block:
        return block.group(1).strip()

    first_array = stripped.find("[")
    first_object = stripped.find("{")
    starts = [index for index in (first_array, first_object) if index >= 0]
    if not starts:
        return stripped

    start = min(starts)
    end_char = "]" if stripped[start] == "[" else "}"
    end = stripped.rfind(end_char)
    if end < start:
        return stripped[start:]
    return stripped[start : end + 1]


def parse_action_plan_json(raw_text: str) -> ActionPlan:
    """Parse raw JSON or fenced JSON into an ActionPlan."""

    candidate = extract_json_candidate(raw_text)
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Action DSL is not valid JSON: {exc}") from exc

    if isinstance(payload, list):
        payload = {"steps": payload}
    if not isinstance(payload, dict):
        raise ValueError("Action DSL must be a JSON object with steps or a JSON array of steps.")

    # Older/provider-generated candidates sometimes express the existing
    # click-table postcondition as a small structured object even though the
    # canonical DSL already has postconditionTexts/postconditionFromContext.
    # Normalize only that lossless shape. Unknown postcondition types or fields
    # remain untouched and therefore continue to fail closed in model
    # validation instead of silently weakening the contract.
    steps = payload.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict) or step.get("action") != "click_table_row_action":
                continue
            postcondition = step.get("postcondition")
            if not isinstance(postcondition, dict):
                continue
            postcondition_type = str(postcondition.get("type") or "").strip().casefold()
            supported_types = {
                "modal-or-panel-contains",
                "page-or-panel-contains",
                "panel-contains",
                "text-visible",
            }
            allowed_keys = {"type", "texts", "text", "fromContext", "from_context"}
            if postcondition_type not in supported_types or not set(postcondition).issubset(allowed_keys):
                continue
            texts = postcondition.get("texts")
            if isinstance(texts, str):
                texts = [texts]
            if not isinstance(texts, list):
                single_text = postcondition.get("text")
                texts = [single_text] if isinstance(single_text, str) else []
            contexts = postcondition.get("fromContext", postcondition.get("from_context", []))
            if isinstance(contexts, str):
                contexts = [contexts]
            if not isinstance(contexts, list):
                contexts = []
            normalized_texts = [str(value).strip() for value in texts if str(value).strip()]
            normalized_contexts = [str(value).strip() for value in contexts if str(value).strip()]
            if not normalized_texts and not normalized_contexts:
                continue
            step.pop("postcondition", None)
            if normalized_texts:
                existing = step.get("postconditionTexts")
                existing_values = existing if isinstance(existing, list) else []
                step["postconditionTexts"] = list(dict.fromkeys([*existing_values, *normalized_texts]))
            if normalized_contexts:
                existing = step.get("postconditionFromContext")
                existing_values = existing if isinstance(existing, list) else []
                step["postconditionFromContext"] = list(
                    dict.fromkeys([*existing_values, *normalized_contexts])
                )

    try:
        return ActionPlan.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


def action_plan_to_json(plan: ActionPlan) -> str:
    """Return normalized, redacted Action DSL JSON."""

    data = plan.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)
    for step in data.get("steps", []):
        if isinstance(step, dict):
            for key in ("username", "password", "captcha", "smsCode", "otp", "mfaCode"):
                if key in step and step[key]:
                    step[key] = "<redacted>"
            if step.get("action") == "fill_field":
                label = str(step.get("label") or "")
                if any(marker in label.lower() for marker in ("password", "passwd", "pwd", "token", "secret")):
                    step["value"] = "<redacted>"
                if any(marker in label for marker in ("密码", "口令", "令牌", "密钥")):
                    step["value"] = "<redacted>"
    return json.dumps(data, ensure_ascii=False, indent=2)


def normalize_runtime_action_plan(plan: ActionPlan) -> ActionPlan:
    """Normalize legacy DSL patterns before any deterministic rendering.

    Generator applies richer plan-aware normalization, while platform-supplied
    prerequisite context and legacy runtime DSL can reach Runner without passing
    through Generator again. Runtime normalization keeps those artifacts on the
    same shared helper path.
    """

    search_markers = (
        "search",
        "keyword",
        "query",
        "filter",
        "搜索",
        "关键词",
        "查询",
        "筛选",
        "检索",
    )
    submit_markers = {"search", "query", "filter", "搜索", "查询", "筛选", "检索"}
    normalized_steps = []
    changed = False
    assertion_changed = False
    search_changed = False

    def malformed_assertion_text(value: str) -> bool:
        """Reject parser fragments before they become executable assertions.

        A malformed platform step can leak a prefix of a quoted menu label
        into the generated DSL (for example ``的“投诉建议``).  Such a value
        is neither a stable page assertion nor a recoverable business target.
        Balanced quotes remain valid so ordinary literal text is unaffected.
        """

        candidate = str(value or "").strip()
        if not candidate:
            return True
        for opening, closing in (("“", "”"), ("‘", "’"), ('"', '"'), ("'", "'"), ("`", "`")):
            if opening in candidate and candidate.count(opening) != candidate.count(closing):
                return True
        return False

    for current in plan.steps:
        if isinstance(current, ExpectTextVisible):
            if malformed_assertion_text(current.text):
                changed = True
                assertion_changed = True
                continue
        elif isinstance(current, (ExpectTextNotVisible, ExpectAnyTextVisible, ExpectPageOrPanelContains)):
            filtered_texts = [text for text in current.texts if not malformed_assertion_text(text)]
            if len(filtered_texts) != len(current.texts):
                changed = True
                assertion_changed = True
                if not filtered_texts:
                    continue
                current = current.model_copy(update={"texts": filtered_texts})
        normalized_steps.append(current)

    source_steps = normalized_steps
    normalized_steps = []
    index = 0
    pagination_changed = False
    while index < len(source_steps):
        current = source_steps[index]
        following = source_steps[index + 1] if index + 1 < len(source_steps) else None
        if isinstance(current, (ClickText, ClickMenuItem)):
            page_match = re.fullmatch(
                r"\s*(?:第\s*(?P<zh>\d+)\s*页|page\s*(?P<en>\d+))\s*",
                current.text,
                flags=re.I,
            )
            if page_match:
                normalized_steps.append(
                    ClickPaginationPage(
                        action="click_pagination_page",
                        page=int(page_match.group("zh") or page_match.group("en")),
                    )
                )
                changed = True
                pagination_changed = True
                index += 1
                continue
        if (
            isinstance(current, FillField)
            and current.value
            and any(marker in current.label.lower().replace(" ", "") for marker in search_markers)
            and isinstance(following, ClickText)
            and following.text.strip().lower() in submit_markers
        ):
            normalized_steps.append(
                Search(
                    action="search",
                    label=current.label,
                    value=current.value,
                    allowEmpty=current.allow_empty,
                    valueSource=current.value_source,
                    evidenceRef=current.evidence_ref,
                    expectedResult=(current.value if current.value_source == "planner-observed" else None),
                )
            )
            changed = True
            search_changed = True
            index += 2
            continue
        normalized_steps.append(current)
        index += 1

    merged_steps = []
    index = 0
    while index < len(normalized_steps):
        current = normalized_steps[index]
        following = normalized_steps[index + 1] if index + 1 < len(normalized_steps) else None
        if (
            isinstance(current, Search)
            and isinstance(following, ClickText)
            and following.text.strip().lower() in submit_markers
        ):
            merged_steps.append(current)
            changed = True
            search_changed = True
            index += 2
            continue
        if (
            isinstance(current, Search)
            and bool(current.value)
            and isinstance(following, ClickText)
            and following.text.strip()
            and following.text.strip() == current.value.strip()
        ):
            merged_steps.append(
                SearchAndSelect(
                    action="search_and_select",
                    label=current.label,
                    value=current.value,
                    result_text=following.text,
                    valueSource=current.value_source,
                    evidenceRef=current.evidence_ref,
                )
            )
            changed = True
            search_changed = True
            index += 2
            continue
        merged_steps.append(current)
        index += 1

    hierarchy_steps = list(merged_steps)
    hierarchy_changed = False
    for step_index in range(len(hierarchy_steps) - 1):
        parent = hierarchy_steps[step_index]
        child = hierarchy_steps[step_index + 1]
        if not (
            isinstance(parent, ExpandSidebarGroup)
            and isinstance(child, ClickSidebarItem)
            and parent.scope == "sidebar"
            and child.scope == "sidebar"
        ):
            continue
        parent_name = " ".join(parent.text.split())
        child_name = " ".join(child.text.split())
        if not parent_name or parent_name.casefold() != child_name.casefold():
            continue
        normalized_parent = parent.model_copy(update={"expected_child": child.text})
        normalized_child = child.model_copy(update={"parent_name": parent.text})
        hierarchy_changed = hierarchy_changed or normalized_parent != parent or normalized_child != child
        hierarchy_steps[step_index] = normalized_parent
        hierarchy_steps[step_index + 1] = normalized_child

    if not changed and not hierarchy_changed:
        return plan
    notes = list(plan.notes)
    if search_changed:
        notes.append("Runtime normalizer moved legacy search flows onto shared search/search_and_select helpers.")
    if assertion_changed:
        notes.append("Runtime normalizer removed malformed parser-fragment assertion text before Runner execution.")
    if pagination_changed:
        notes.append("Runtime normalizer moved numbered-page clicks onto the shared pagination helper.")
    if hierarchy_changed:
        notes.append(
            "Runtime normalizer scoped same-name sidebar child navigation to its expanded parent group."
        )
    return ActionPlan(
        steps=hierarchy_steps,
        notes=notes,
    )


def action_plan_metadata(plan: ActionPlan) -> dict[str, Any]:
    """Return small audit metadata for UI and artifacts."""

    actions = [step.action for step in plan.steps]
    helper_by_action = {
        "login_with_fields": "loginWithFields",
        "click_menu_item": "clickMenuItem",
        "expand_sidebar_group": "expandSidebarGroup",
        "click_sidebar_item": "clickSidebarItem",
        "click_table_row_action": "clickTableRowAction",
        "capture_order_number": "captureOrderNumber",
        "click_text": "clickTextAndMaybeSwitchPage",
        "click_pagination_page": "clickPaginationPage",
        "search": "searchByLabel",
        "search_and_select": "searchAndSelectResult",
        "select_option": "selectOptionByLabel",
        "expect_page_or_panel_contains": "expectPageOrPanelContains",
        "expect_text_not_visible": "expectPageOrPanelNotContains",
    }
    business_context_variables: list[str] = []
    existing_business_values: list[dict[str, str]] = []
    context_producers: list[dict[str, str]] = []
    context_consumers: list[dict[str, str]] = []
    for step in plan.steps:
        if isinstance(step, (FillField, Search, SearchAndSelect)) and step.value_source == "planner-observed":
            existing_business_values.append(
                {
                    "field": step.label,
                    "value": step.value or "",
                    "source": step.value_source,
                    "evidenceRef": step.evidence_ref or "",
                }
            )
        if isinstance(step, CaptureOrderNumber):
            business_context_variables.append(step.context_key)
            context_producers.append(
                {
                    "contextKey": step.context_key,
                    "action": step.action,
                    "sourceType": step.source_type or "",
                    "sourceRef": step.source_ref or "",
                    "evidenceRef": step.evidence_ref or "",
                }
            )
        if isinstance(step, ClickTableRowAction):
            if step.row_text_from_context:
                business_context_variables.append(step.row_text_from_context)
                context_consumers.append({"contextKey": step.row_text_from_context, "action": step.action})
            if isinstance(step.row_match, (ColumnValueRowMatch, BusinessKeyRowMatch)):
                if step.row_match.value_from_context:
                    business_context_variables.append(step.row_match.value_from_context)
                    context_consumers.append({"contextKey": step.row_match.value_from_context, "action": step.action})
            elif isinstance(step.row_match, MultiColumnRowMatch):
                business_context_variables.extend(
                    condition.value_from_context
                    for condition in step.row_match.conditions
                    if condition.value_from_context
                )
                context_consumers.extend(
                    {"contextKey": condition.value_from_context, "action": step.action}
                    for condition in step.row_match.conditions
                    if condition.value_from_context
                )
            business_context_variables.extend(step.postcondition_from_context)
            context_consumers.extend(
                {"contextKey": value, "action": step.action}
                for value in step.postcondition_from_context
            )
        if isinstance(step, Search) and step.value_from_context:
            business_context_variables.append(step.value_from_context)
            context_consumers.append({"contextKey": step.value_from_context, "action": step.action})

    return {
        "step_count": len(plan.steps),
        "actions": actions,
        "uses_table_helper": "click_table_row_action" in actions,
        "uses_modal_helper": any(
            action in actions
            for action in ("expect_modal_open", "close_modal", "expect_modal_closed", "return_from_detail")
        ),
        "uses_select_helper": "select_option" in actions,
        "uses_search_helper": any(action in actions for action in ("search", "search_and_select")),
        "uses_page_or_panel_assertion": "expect_page_or_panel_contains" in actions,
        "business_context_variables": list(dict.fromkeys(business_context_variables)),
        "existing_business_values": existing_business_values,
        "context_data_flow": {"producers": context_producers, "consumers": context_consumers},
        "required_helpers": list(
            dict.fromkeys(helper_by_action[action] for action in actions if action in helper_by_action)
        ),
    }
