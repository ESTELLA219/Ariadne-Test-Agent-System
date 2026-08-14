"""Deterministic Generator risk checks for Action DSL and rendered TypeScript.

The checks intentionally stay independent from the LLM.  Generator uses them
before handing code to Runner, and Runner repeats the code-only checks as a
defence in depth for persisted or manually supplied specs.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Iterable, Literal

from .action_models import (
    ActionPlan,
    CaptureOrderNumber,
    BusinessKeyRowMatch,
    ClickMenuItem,
    ClickSidebarItem,
    ClickTableRowAction,
    ClickText,
    ColumnValueRowMatch,
    ExpandSidebarGroup,
    ExpectAnyTextVisible,
    ExpectModalOpen,
    ExpectPageInteractive,
    ExpectPageOrPanelContains,
    ExpectTextVisible,
    ExpectUrlContains,
    FillField,
    MultiColumnRowMatch,
    PositionRowMatch,
    Search,
    SearchAndSelect,
)
from .business_data_contract import (
    evidence_for_field,
    field_explicitly_allows_empty,
    field_is_search_or_filter,
    field_is_runtime_credential,
    field_requires_existing_value,
    is_concrete_business_value,
    requirement_existing_clauses,
)
from .env_vars import env_name_from_placeholder


RiskSeverity = Literal["warning", "error"]


@dataclass(frozen=True)
class GeneratorRiskFinding:
    rule_id: str
    severity: RiskSeverity
    message: str
    evidence: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


_DYNAMIC_OBJECT_MARKERS = (
    "本次创建",
    "本次生成",
    "刚刚创建",
    "刚生成",
    "新建订单",
    "当前订单",
    "目标订单",
    "createdordernumber",
    "created order",
    "just created",
    "current order",
    "target order",
)
_MENU_MARKERS = ("menu", "sidebar", "菜单", "侧栏", "侧边栏", "左侧栏", "导航")
_HIGH_FREQUENCY_TEXTS = ("订单", "详情", "查看", "管理", "确定", "提交", "保存")
_NON_UNIQUE_PAGE_MARKERS = {
    "\u8ba2\u5355",
    "\u7edf\u4e00\u8ba2\u5355",
    "\u8ba2\u5355\u7ba1\u7406",
    "\u8ba2\u5355\u8be6\u60c5",
    "\u9996\u9875",
    "\u5de5\u4f5c\u53f0",
    "\u8be6\u60c5",
    "\u67e5\u770b",
    "\u5217\u8868",
    "\u7ba1\u7406",
    "orders",
    "order management",
    "order details",
    "home",
    "dashboard",
    "details",
    "list",
}
_CJK_SCOPE_REGION_SUFFIXES = (
    "\u5217\u8868",
    "\u533a\u57df",
    "\u5361\u7247",
    "\u9762\u677f",
    "\u8868\u683c",
)


def _compact_evidence(value: str, *, limit: int = 240) -> str:
    compact = re.sub(r"\s+", " ", value).strip()
    return compact if len(compact) <= limit else compact[: limit - 3] + "..."


def _code_matches(pattern: str, code: str, *, flags: int = re.I | re.S) -> Iterable[re.Match[str]]:
    return re.finditer(pattern, code, flags=flags)


def _explicit_position_requested(text: str) -> bool:
    return bool(
        re.search(
            r"第\s*\d{1,8}\s*(?:条|行|个)(?:记录|数据|订单|结果)?"
            r"|(?:the\s+)?\d{1,8}(?:st|nd|rd|th)\s+(?:visible\s+)?(?:row|record|result)"
            r"|(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+"
            r"(?:visible\s+)?(?:row|record|result)"
            r"|(?:position|row\s+position)\s*(?:=|:|is)?\s*\d{1,8}",
            text,
            flags=re.I,
        )
    )


def _explicit_serial_requested(text: str) -> bool:
    return bool(
        re.search(
            r"(?:序号|编号|serial|no\.?)\s*(?:为|=|:|：)?\s*[`\"'“”]?\d{1,8}",
            text,
            flags=re.I,
        )
    )


def _scope_text_looks_content_derived(value: str) -> bool:
    """Reject a region label that appears concatenated with row/body content.

    Spaces alone are intentionally not suspicious because labels such as
    "Pending orders" are valid.  The rule requires sentence-like content,
    a short CJK region label followed by a substantial tail, or extreme length.
    """

    text = re.sub(r"\s+", " ", value).strip()
    if len(text) > 96:
        return True
    has_cjk = bool(re.search(r"[\u3400-\u9fff]", text))
    if has_cjk and len(text) > 16 and re.search(r"[\u3002\uff01\uff1f\uff1b\uff0c]", text):
        return True

    parts = text.split(" ")
    if has_cjk and len(parts) > 1:
        first = parts[0]
        trailing_content = "".join(parts[1:])
        if any(first.endswith(suffix) for suffix in _CJK_SCOPE_REGION_SUFFIXES) and len(trailing_content) >= 8:
            return True

    compact = re.sub(r"\s+", "", text)
    for suffix in _CJK_SCOPE_REGION_SUFFIXES:
        boundary = compact.find(suffix)
        if 0 <= boundary <= 10 and len(compact[boundary + len(suffix) :]) >= 16:
            return True
    return False


def _ts_property_expression(body: str, name: str) -> str:
    match = re.search(rf"\b{re.escape(name)}\s*:\s*(?P<value>[^,\n}}]+)", body, flags=re.I)
    return match.group("value").strip() if match else ""


def _ts_string_literal(expression: str) -> str | None:
    cleaned = expression.strip()
    match = re.fullmatch(r"(?P<quote>['\"])(?P<value>[\s\S]*)(?P=quote)", cleaned)
    if not match:
        return None
    value = match.group("value")
    return re.sub(r"\\(['\"\\])", r"\1", value)


def _env_name_from_expression(expression: str) -> str:
    match = re.search(r"\bprocess\.env\.([A-Z][A-Z0-9_]*)\b", expression)
    return match.group(1) if match else ""


def _g013_code_finding(label: str, message: str, evidence: str) -> GeneratorRiskFinding:
    return GeneratorRiskFinding(
        "G013",
        "error",
        message,
        _compact_evidence(evidence),
        (
            f"让 Planner 从当前页面列表、表格或只读详情中读取字段“{label}”的真实非空值，记录 "
            "EXISTING_VALUE 来源和证据，再用同一值填写并校验结果；无法取得时返回 TEST_DATA_REQUIRED。"
        ),
    )


def _existing_value_code_findings(code: str, business_context: str) -> list[GeneratorRiskFinding]:
    if not requirement_existing_clauses(business_context):
        return []

    findings: list[GeneratorRiskFinding] = []
    search_calls = re.finditer(
        r"\bsearchByLabel\s*\(\s*[^,]+,\s*\{(?P<body>[\s\S]{0,1800}?)\}\s*\)",
        code,
        flags=re.I,
    )
    for match in search_calls:
        body = match.group("body")
        label = _ts_string_literal(_ts_property_expression(body, "label")) or ""
        if not label or field_explicitly_allows_empty(business_context, label):
            continue
        if not field_requires_existing_value(business_context, label):
            continue
        value_expression = _ts_property_expression(body, "value")
        env_name = _env_name_from_expression(value_expression)
        if env_name and not field_is_runtime_credential(business_context, label):
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”要求使用页面中已存在的业务值，但代码改为读取环境变量 {env_name}；变量缺失时会输入空值。TEST_DATA_REQUIRED。",
                    match.group(0),
                )
            )
            continue
        literal = _ts_string_literal(value_expression)
        if literal is not None and not literal.strip():
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”要求使用页面中已存在的业务值，但搜索值为空。TEST_DATA_REQUIRED。",
                    match.group(0),
                )
            )
            continue
        expected_expression = _ts_property_expression(body, "expectedResult")
        expected = _ts_string_literal(expected_expression)
        if literal is not None and expected != literal:
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”输入了已有业务值，但搜索没有用 expectedResult 校验同一值是否出现在结果中。",
                    match.group(0),
                )
            )

    direct_fill_pattern = re.compile(
        r"getBy(?:Label|Placeholder)\(\s*(?P<quote>['\"])(?P<label>.*?)(?P=quote)\s*\)"
        r"(?P<body>[\s\S]{0,900}?)\.fill\(\s*(?P<value>[^;\n]+?)\s*\);",
        flags=re.I,
    )
    seen_direct: set[tuple[str, str]] = set()
    for match in direct_fill_pattern.finditer(code):
        label = match.group("label").strip()
        value_expression = match.group("value").strip()
        key = (label.casefold(), value_expression)
        if key in seen_direct:
            continue
        seen_direct.add(key)
        if (
            not label
            or field_explicitly_allows_empty(business_context, label)
            or not field_requires_existing_value(business_context, label)
        ):
            continue
        env_name = _env_name_from_expression(value_expression)
        if env_name and not field_is_runtime_credential(business_context, label):
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”要求使用页面中已存在的业务值，但代码读取 {env_name}，无法证明它来自当前页面；变量缺失时还会输入空值。TEST_DATA_REQUIRED。",
                    match.group(0),
                )
            )
            continue
        literal = _ts_string_literal(value_expression)
        if literal is not None and not literal.strip():
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”要求使用页面中已存在的业务值，但填写值为空。TEST_DATA_REQUIRED。",
                    match.group(0),
                )
            )
            continue
        post_fill = code[match.end() : match.end() + 700]
        if "toHaveValue" not in post_fill:
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”填写后没有使用 toHaveValue 校验输入框实际保留了同一业务值，不能据此判定步骤通过。",
                    match.group(0),
                )
            )
            continue
        if field_is_search_or_filter(business_context, label):
            findings.append(
                _g013_code_finding(
                    label,
                    f"字段“{label}”是搜索/筛选条件；仅校验输入框值仍不足以证明已有记录命中，必须使用 searchByLabel 的 expectedResult 校验同一业务值。",
                    match.group(0),
                )
            )
    return findings


def analyze_generated_code(code: str, business_context: str = "") -> list[GeneratorRiskFinding]:
    """Apply code-level G001-G013 checks that can be proven from TypeScript."""

    findings: list[GeneratorRiskFinding] = []

    unscoped_text_locator_pattern = re.compile(
        r"(?P<locator>\b(?:page|activePage)\s*\.\s*getByText\s*\((?P<args>[\s\S]{0,500}?)\))",
        flags=re.I,
    )
    for match in unscoped_text_locator_pattern.finditer(code):
        locator = match.group("locator")
        args = match.group("args")
        exact_true = bool(re.search(r"\bexact\s*:\s*true\b", args, flags=re.I))
        if not exact_true:
            findings.append(
                GeneratorRiskFinding(
                    "G009",
                    "error",
                    "Unscoped fuzzy page.getByText/activePage.getByText is unsafe for every Locator use, including assertions and waits.",
                    _compact_evidence(locator),
                    "Use URL, a unique scoped business marker, expectActionCompleted, or expectPageOrPanelContains.",
                )
            )

        literal_match = re.match(r"\s*(['\"])(?P<text>.*?)\1", args, flags=re.S)
        if literal_match and _is_non_unique_page_marker(literal_match.group("text")):
            findings.append(
                GeneratorRiskFinding(
                    "G010",
                    "error",
                    "A non-unique navigation/page name is used as a global page marker.",
                    _compact_evidence(locator),
                    "Verify an observed URL and a unique business-page marker instead of repeating menu, breadcrumb, or tab text.",
                )
            )

    ordered_text_pattern = (
        r"getByText\([\s\S]{0,220}?\)\s*\.\s*(?:first|last|nth)\s*\([^;\n]*\)"
    )
    for match in _code_matches(ordered_text_pattern, code):
        findings.append(
            GeneratorRiskFinding(
                "G001",
                "error",
                "Text locator uses DOM order selection instead of semantic uniqueness.",
                _compact_evidence(match.group(0)),
                "Use a scoped exact role/label/testid locator or a deterministic helper.",
            )
        )

    direct_text_click_pattern = r"(?:page|activePage)\s*\.\s*getByText\([^;\n]{1,220}\)\s*\.\s*click\s*\("
    for match in _code_matches(direct_text_click_pattern, code):
        evidence = _compact_evidence(match.group(0))
        findings.append(
            GeneratorRiskFinding(
                "G002",
                "warning",
                "Direct text click bypasses menu/sidebar semantics and stable helpers.",
                evidence,
                "Use expandSidebarGroup, clickSidebarItem, or a more specific helper.",
            )
        )
        if any(text in evidence for text in _HIGH_FREQUENCY_TEXTS):
            findings.append(
                GeneratorRiskFinding(
                    "G006",
                    "error",
                    "A high-frequency label is clicked with an unscoped page text locator.",
                    evidence,
                    "Constrain the action by role, scope, target row, and a postcondition.",
                )
            )
        findings.append(
            GeneratorRiskFinding(
                "G008",
                "error",
                "A potentially multi-match text locator has no explicit ambiguity handling.",
                evidence,
                "Use a deterministic resolver that rejects close or multiple candidates.",
            )
        )

    global_row_action_pattern = (
        r"getByRole\(\s*['\"](?:button|link)['\"][^\n;]{0,220}"
        r"(?:详情|查看|detail|view)[^\n;]{0,120}\)\s*\.\s*(?:first|last|nth)\s*\([^;\n]*\)\s*\.\s*click"
    )
    for match in _code_matches(global_row_action_pattern, code):
        findings.append(
            GeneratorRiskFinding(
                "G003",
                "error",
                "Table/list action is selected globally instead of inside a stable target row.",
                _compact_evidence(match.group(0)),
                "Locate the business row first and call clickTableRowAction.",
            )
        )

    for match in _code_matches(r"(?:nth-child|nth-of-type)\s*\(|\.el-menu\s*>\s*[^'\"\n]*nth", code):
        findings.append(
            GeneratorRiskFinding(
                "G007",
                "error",
                "Structural CSS order selector is used as a primary locator.",
                _compact_evidence(match.group(0)),
                "Use accessible semantics, stable attributes, or a scoped helper.",
            )
        )

    dynamic_business_object = any(marker in business_context.lower() for marker in _DYNAMIC_OBJECT_MARKERS)
    table_calls = _code_matches(r"clickTableRowAction\([\s\S]{0,1200}?\n\s*\}\s*\)", code)
    for match in table_calls:
        call = match.group(0)
        uses_position = bool(
            re.search(r"\brow\s*:\s*\d+", call)
            or re.search(r"\btype\s*:\s*['\"]position['\"]", call)
        )
        uses_serial_column = bool(
            re.search(r"\bcolumn\s*:\s*['\"]序号['\"]", call)
            and re.search(r"\boperator\s*:\s*['\"]equals['\"]", call)
        )
        uses_context = "requireRunContextValue" in call or "rowTextFromContext" in call
        if uses_position and not _explicit_position_requested(business_context):
            findings.append(
                GeneratorRiskFinding(
                    "G004",
                    "error",
                    "Rendered table action uses a positional RowMatch that was not explicitly requested.",
                    _compact_evidence(call),
                    "Use a column/business-key RowMatch, or preserve an explicit Nth-record requirement from Planner.",
                )
            )
        if dynamic_business_object and uses_position and not uses_context:
            findings.append(
                GeneratorRiskFinding(
                    "G004",
                    "error",
                    "Rendered table action uses position for a dynamic business object.",
                    _compact_evidence(call),
                    "Capture and consume a stable Run Context business key.",
                )
            )
        if (
            dynamic_business_object
            and uses_serial_column
            and not uses_context
            and not _explicit_serial_requested(business_context)
        ):
            findings.append(
                GeneratorRiskFinding(
                    "G004",
                    "error",
                    "Rendered table action substitutes a serial value for an unspecified dynamic business object.",
                    _compact_evidence(call),
                    "Capture and consume the created business key, unless the user explicitly requested that serial.",
                )
            )

    findings.extend(_existing_value_code_findings(code, business_context))
    return _deduplicate(findings)


def _line_mentions_target_and_marker(plan: str, target: str, markers: tuple[str, ...]) -> bool:
    normalized_target = target.strip().lower()
    if not normalized_target:
        return False
    lines = plan.splitlines()
    for index, line in enumerate(lines):
        lower = line.lower()
        if normalized_target not in lower:
            continue
        nearby = "\n".join(lines[max(0, index - 3) : index + 4]).lower()
        if any(marker in nearby for marker in markers):
            return True
    return False


def _has_following_postcondition(steps: list[object], index: int) -> bool:
    assertion_types = (
        ExpectTextVisible,
        ExpectAnyTextVisible,
        ExpectPageOrPanelContains,
        ExpectModalOpen,
        ExpectUrlContains,
        ExpectPageInteractive,
    )
    return any(isinstance(step, assertion_types) for step in steps[index + 1 : index + 3])


def _normalized_marker(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def _is_non_unique_page_marker(value: str) -> bool:
    normalized = _normalized_marker(value)
    return normalized in _NON_UNIQUE_PAGE_MARKERS


def _is_action_completion_marker(value: str) -> bool:
    normalized = _normalized_marker(value)
    return any(
        marker in normalized
        for marker in ("成功", "已保存", "完成", "saved", "success", "submitted", "done")
    )


def _row_match_context_keys(step: ClickTableRowAction) -> list[str]:
    match = step.row_match
    if isinstance(match, (ColumnValueRowMatch, BusinessKeyRowMatch)):
        return [match.value_from_context] if match.value_from_context else []
    if isinstance(match, MultiColumnRowMatch):
        return [
            condition.value_from_context
            for condition in match.conditions
            if condition.value_from_context
        ]
    return []


def _step_uses_context_key(step: object, context_key: str) -> bool:
    """Whether a later DSL step consumes a captured business value.

    Run Context is deliberately a data dependency, not a best-effort page
    assertion.  A capture with no consumer is an invented business action and
    must never make it into a generated test.
    """

    if isinstance(step, Search):
        return step.value_from_context == context_key
    if isinstance(step, ClickTableRowAction):
        return context_key in {
            step.row_text_from_context,
            *_row_match_context_keys(step),
            *step.postcondition_from_context,
        }
    return False


def _row_match_position(step: ClickTableRowAction) -> int | None:
    if isinstance(step.row_match, PositionRowMatch):
        return step.row_match.position
    return step.row


def _row_match_serial(step: ClickTableRowAction) -> str | None:
    if step.serial:
        return step.serial
    match = step.row_match
    if isinstance(match, ColumnValueRowMatch) and _normalized_marker(match.column) == _normalized_marker("序号"):
        return match.value
    return None


def _existing_value_action_indexes(action_plan: ActionPlan, approved_plan: str) -> set[int]:
    value_steps = [
        (index, step)
        for index, step in enumerate(action_plan.steps)
        if isinstance(step, (FillField, Search, SearchAndSelect))
        and not field_is_runtime_credential(approved_plan, step.label)
    ]
    direct = {
        index
        for index, step in value_steps
        if field_requires_existing_value(approved_plan, step.label)
        and not field_explicitly_allows_empty(approved_plan, step.label)
    }
    if direct or not requirement_existing_clauses(approved_plan):
        return direct
    if len(value_steps) == 1:
        return {value_steps[0][0]}
    return set()


def _existing_value_action_findings(
    action_plan: ActionPlan,
    approved_plan: str,
    requirement_text: str,
) -> list[GeneratorRiskFinding]:
    findings: list[GeneratorRiskFinding] = []
    required_indexes = _existing_value_action_indexes(action_plan, requirement_text)
    for index in sorted(required_indexes):
        step = action_plan.steps[index]
        if not isinstance(step, (FillField, Search, SearchAndSelect)):
            continue
        label = step.label
        if field_explicitly_allows_empty(requirement_text, label):
            continue

        if isinstance(step, FillField) and step.value_env:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "An existing-business-value field cannot be replaced by a runtime environment variable with an empty fallback.",
                    f"step {index + 1}: field={label!r}, valueEnv={step.value_env!r}",
                    "Planner must observe a real non-empty value on the current page and record its EXISTING_VALUE source/evidence. TEST_DATA_REQUIRED if none is available.",
                )
            )
            continue

        if isinstance(step, Search) and step.value_from_context:
            # G004 separately proves that the controlled context has a producer.
            continue

        value = str(step.value or "").strip()
        if not is_concrete_business_value(value) or env_name_from_placeholder(value):
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "An existing-business-value requirement received an empty or unresolved value.",
                    f"step {index + 1}: field={label!r}, value={value!r}",
                    "Use the Planner-observed non-empty value for this field. Explicit empty tests remain valid only when that same field says empty/blank/clear. TEST_DATA_REQUIRED otherwise.",
                )
            )
            continue

        observed = evidence_for_field(approved_plan, label)
        if observed is None:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "Planner did not provide a field-matched EXISTING_VALUE record, so Generator cannot prove that the literal exists.",
                    f"step {index + 1}: field={label!r}, value={value!r}",
                    "Rerun Planner Explorer on the current list/table/detail and record field, concrete value, source, and evidence. TEST_DATA_REQUIRED if the page has no usable record.",
                )
            )
            continue

        if value != observed.value:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "Generator changed the Planner-observed existing business value.",
                    f"step {index + 1}: field={label!r}, generated={value!r}, observed={observed.value!r}",
                    "Use the exact value from the matching EXISTING_VALUE record; do not guess or substitute another field's data.",
                )
            )
            continue

        if step.value_source != "planner-observed" or step.evidence_ref != observed.evidence:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "The existing business value is missing its Planner-observed provenance.",
                    f"step {index + 1}: field={label!r}, valueSource={step.value_source!r}, evidenceRef={step.evidence_ref!r}",
                    "Set valueSource=planner-observed and copy evidenceRef from the matching EXISTING_VALUE record.",
                )
            )
            continue

        if isinstance(step, Search) and step.expected_result != value:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "An existing-value search must verify that the same value appears in the results.",
                    f"step {index + 1}: field={label!r}, value={value!r}, expectedResult={step.expected_result!r}",
                    "Set expectedResult to the exact entered value so a filled field alone cannot pass the case.",
                )
            )
        if isinstance(step, SearchAndSelect) and step.result_text != value:
            findings.append(
                GeneratorRiskFinding(
                    "G013",
                    "error",
                    "An existing-value search-and-select must select the same Planner-observed value.",
                    f"step {index + 1}: field={label!r}, value={value!r}, resultText={step.result_text!r}",
                    "Use the exact observed value for both value and resultText.",
                )
            )
    return findings


def analyze_action_plan(
    action_plan: ActionPlan,
    approved_plan: str = "",
    *,
    requirement_text: str = "",
) -> list[GeneratorRiskFinding]:
    """Apply semantic checks that require the approved plan or Action DSL."""

    findings: list[GeneratorRiskFinding] = []
    lower_plan = approved_plan.lower()
    dynamic_object = any(marker in lower_plan for marker in _DYNAMIC_OBJECT_MARKERS)
    assigned_context: set[str] = set()
    navigation_targets: list[str] = []
    last_navigation_index = -1

    for index, step in enumerate(action_plan.steps):
        if isinstance(step, CaptureOrderNumber):
            assigned_context.add(step.context_key)
            if not (step.source_type and step.source_ref and step.evidence_ref):
                findings.append(
                    GeneratorRiskFinding(
                        "G011",
                        "error",
                        "A required Run Context producer has no evidence-backed source declaration.",
                        f"step {index + 1}: {step.context_key}",
                        "Declare sourceType, sourceRef, and evidenceRef from a real network response, page result, table delta, receipt, or explicit DOM observation; never infer a producer from a label.",
                    )
                )
            if not any(
                _step_uses_context_key(candidate, step.context_key)
                for candidate in action_plan.steps[index + 1 :]
            ):
                findings.append(
                    GeneratorRiskFinding(
                        "G011",
                        "error",
                        "Run Context capture has no later business consumer and would invent an unnecessary order-number assertion.",
                        f"step {index + 1}: {step.action} -> {step.context_key}",
                        "Remove the capture, or consume it in a later exact search/table business-key action.",
                    )
                )

        if isinstance(step, ClickText) and _line_mentions_target_and_marker(
            approved_plan,
            step.text,
            _MENU_MARKERS,
        ):
            findings.append(
                GeneratorRiskFinding(
                    "G002",
                    "error",
                    "Planner describes a menu/sidebar target but DSL uses generic click_text.",
                    step.text,
                    "Use expand_sidebar_group or click_sidebar_item.",
                )
            )

        if isinstance(step, ClickText) and step.scope_text and _scope_text_looks_content_derived(step.scope_text):
            findings.append(
                GeneratorRiskFinding(
                    "G012",
                    "error",
                    "click_text scopeText appears to concatenate a semantic region label with record title or body content.",
                    f"step {index + 1}: scopeText={step.scope_text!r}",
                    "Use one short, exact, visibly observed region label such as '消息列表'; never append row titles, notification text, or body sentences to widen the scope.",
                )
            )

        if isinstance(step, (ClickMenuItem, ClickSidebarItem, ClickText, SearchAndSelect)):
            last_navigation_index = index
        if isinstance(step, (ClickMenuItem, ClickSidebarItem)):
            navigation_targets.append(step.text)
        if isinstance(step, ExpandSidebarGroup) and step.expected_child:
            navigation_targets.append(step.expected_child)

        if (
            isinstance(step, ClickSidebarItem)
            and step.expected_text
            and not (step.expected_url_contains or "").strip()
            and (
                _is_non_unique_page_marker(step.expected_text)
                or _normalized_marker(step.expected_text) == _normalized_marker(step.text)
            )
        ):
            findings.append(
                GeneratorRiskFinding(
                    "G010",
                    "error",
                    "click_sidebar_item uses a non-unique navigation label as its page-level expectedText.",
                    f"step {index + 1}: expectedText={step.expected_text!r}",
                    "Use expectedUrlContains and a distinct unique business-page marker.",
                )
            )

        if isinstance(step, ExpectTextVisible):
            has_route_checkpoint = any(
                isinstance(candidate, ExpectUrlContains) and bool(candidate.text.strip())
                for candidate in action_plan.steps[last_navigation_index + 1 : index]
            )
            recent_navigation = {
                _normalized_marker(value)
                for value in navigation_targets[-4:]
            }
            if (
                not has_route_checkpoint
                and (
                    _is_non_unique_page_marker(step.text)
                    or _normalized_marker(step.text) in recent_navigation
                )
            ):
                findings.append(
                    GeneratorRiskFinding(
                        "G010",
                        "error",
                        "expect_text_visible repeats a non-unique menu/breadcrumb/tab page name as a global page marker.",
                        f"step {index + 1}: {step.text!r}",
                        "Use an observed URL plus expect_page_or_panel_contains with a unique business marker.",
                    )
                )

        if isinstance(step, ExpectAnyTextVisible):
            has_route_checkpoint = any(
                isinstance(candidate, ExpectUrlContains) and bool(candidate.text.strip())
                for candidate in action_plan.steps[last_navigation_index + 1 : index]
            )
            meaningful = [text for text in step.texts if not _is_action_completion_marker(text)]
            recent_navigation = {
                _normalized_marker(value)
                for value in navigation_targets[-4:]
            }
            unsafe = [
                text
                for text in meaningful
                if _is_non_unique_page_marker(text)
                or _normalized_marker(text) in recent_navigation
            ]
            if unsafe and not has_route_checkpoint:
                findings.append(
                    GeneratorRiskFinding(
                        "G010",
                        "error",
                        "expect_any_text_visible can pass on a non-unique navigation/page name.",
                        f"step {index + 1}: {unsafe!r}",
                        "Remove generic navigation alternatives; verify an observed URL and a unique business-page marker.",
                    )
                )

        if isinstance(step, ExpectPageOrPanelContains):
            has_route_checkpoint = any(
                isinstance(candidate, ExpectUrlContains) and bool(candidate.text.strip())
                for candidate in action_plan.steps[last_navigation_index + 1 : index]
            )
            literal_texts = [text for text in step.texts if isinstance(text, str)]
            if (
                literal_texts
                and not has_route_checkpoint
                and all(_is_non_unique_page_marker(text) for text in literal_texts)
            ):
                findings.append(
                    GeneratorRiskFinding(
                        "G010",
                        "error",
                        "expect_page_or_panel_contains contains only non-unique navigation/page names.",
                        f"step {index + 1}: {literal_texts!r}",
                        "Add a unique observed business marker and preferably an observed URL assertion.",
                    )
                )

        if isinstance(step, ClickTableRowAction):
            required_context = [
                value
                for value in [
                    step.row_text_from_context,
                    *_row_match_context_keys(step),
                    *step.postcondition_from_context,
                ]
                if value
            ]
            for context_key in required_context:
                if context_key not in assigned_context:
                    findings.append(
                        GeneratorRiskFinding(
                            "G004",
                            "error",
                            "A dynamic business context value is consumed before it is captured.",
                            f"step {index + 1}: {context_key}",
                            "Add capture_order_number before the table/search action; do not invent a fallback value.",
                        )
                    )
            has_stable_target = bool(
                (step.row_text and step.row_text.strip())
                or (step.row_text_from_context and step.row_text_from_context.strip())
                or (
                    step.row_match is not None
                    and not isinstance(step.row_match, PositionRowMatch)
                )
            )
            position = _row_match_position(step)
            serial = _row_match_serial(step)
            if position is not None and not _explicit_position_requested(approved_plan):
                findings.append(
                    GeneratorRiskFinding(
                        "G004",
                        "error",
                        "A positional table RowMatch was not explicitly requested by Planner or the user.",
                        f"position={position}",
                        "Use a column/business-key RowMatch unless the approved plan explicitly requests the Nth record.",
                    )
                )
            if serial and not _explicit_serial_requested(approved_plan):
                findings.append(
                    GeneratorRiskFinding(
                        "G004",
                        "error",
                        "A serial column value was not present in the approved plan.",
                        f"serial={serial!r}",
                        "Preserve an observed/user-specified serial or use a stable business-key RowMatch.",
                    )
                )
            if dynamic_object and not has_stable_target and position is not None:
                findings.append(
                    GeneratorRiskFinding(
                        "G004",
                        "error",
                        "A dynamic business object is located by row position.",
                        f"position={position!r}",
                        "Capture a stable business key and use rowTextFromContext.",
                    )
                )
            if dynamic_object and serial and not _explicit_serial_requested(approved_plan):
                findings.append(
                    GeneratorRiskFinding(
                        "G004",
                        "error",
                        "A dynamic business object is replaced by an unspecified serial value.",
                        f"serial={serial!r}",
                        "Capture and consume the dynamic business key, unless the user explicitly requested the serial.",
                    )
                )

        if isinstance(step, Search) and step.value_from_context and step.value_from_context not in assigned_context:
            findings.append(
                GeneratorRiskFinding(
                    "G004",
                    "error",
                    "Search consumes a dynamic business context value before it is captured.",
                    f"step {index + 1}: {step.value_from_context}",
                    "Capture the order number before searching; do not substitute a fixed value.",
                )
            )

        if isinstance(step, (ExpandSidebarGroup, ClickSidebarItem, ClickTableRowAction, ClickMenuItem, ClickText)):
            has_embedded_postcondition = bool(
                getattr(step, "expected_child", None)
                or getattr(step, "expected_url_contains", None)
                or getattr(step, "expected_text", None)
                or getattr(step, "postcondition_texts", None)
                or getattr(step, "postcondition_from_context", None)
            )
            if not has_embedded_postcondition and not _has_following_postcondition(action_plan.steps, index):
                findings.append(
                    GeneratorRiskFinding(
                        "G005",
                        "error",
                        "Key click has no explicit postcondition in the helper call or following DSL steps.",
                        f"step {index + 1}: {step.action}",
                        "Add a URL, page marker, child-menu, panel, or business-data postcondition.",
                    )
                )

    findings.extend(
        _existing_value_action_findings(
            action_plan,
            approved_plan,
            requirement_text or approved_plan,
        )
    )
    return _deduplicate(findings)


def analyze_generator_risks(
    action_plan: ActionPlan,
    code: str,
    approved_plan: str = "",
    *,
    requirement_text: str = "",
) -> list[GeneratorRiskFinding]:
    requirement = requirement_text or approved_plan
    return _deduplicate(
        [
            *analyze_action_plan(
                action_plan,
                approved_plan,
                requirement_text=requirement,
            ),
            *analyze_generated_code(code, business_context=requirement),
        ]
    )


def blocking_findings(findings: Iterable[GeneratorRiskFinding]) -> list[GeneratorRiskFinding]:
    return [finding for finding in findings if finding.severity == "error"]


def risk_summary(findings: Iterable[GeneratorRiskFinding]) -> dict[str, object]:
    items = list(findings)
    high_risk = blocking_findings(items)
    return {
        "high_risk_count": len(high_risk),
        "warning_count": len(items) - len(high_risk),
        "findings": [finding.to_dict() for finding in items],
    }


def format_blocking_risk_error(findings: Iterable[GeneratorRiskFinding]) -> str | None:
    blocked = blocking_findings(findings)
    if not blocked:
        return None
    details = "; ".join(
        f"{item.rule_id}: {item.message}" + (f" [{item.evidence}]" if item.evidence else "")
        for item in blocked
    )
    return f"Generator high-risk locator checks rejected the artifact: {details}"


def _deduplicate(findings: Iterable[GeneratorRiskFinding]) -> list[GeneratorRiskFinding]:
    result: list[GeneratorRiskFinding] = []
    seen: set[tuple[str, str, str]] = set()
    for finding in findings:
        key = (finding.rule_id, finding.message, finding.evidence)
        if key in seen:
            continue
        seen.add(key)
        result.append(finding)
    return result
