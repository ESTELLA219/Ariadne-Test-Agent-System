"""Render deterministic Playwright Test code from the Action DSL."""

from __future__ import annotations

import re
from json import dumps

from .env_vars import credential_env_name_for_field, env_name_from_placeholder
from .action_schema import ensure_final_action_plan_valid
from .action_models import (
    AddTodo,
    ActionPlan,
    CaptureOrderNumber,
    BusinessKeyRowMatch,
    CloseModal,
    ColumnValueRowMatch,
    ClickMenuItem,
    ClickSidebarItem,
    ClickTableRowAction,
    ClickText,
    ClickPaginationPage,
    CompleteTodo,
    ExpectModalOpen,
    ExpectAnyTextVisible,
    ExpectModalClosed,
    ExpectPageOrPanelContains,
    ExpectPageInteractive,
    ExpectTextVisible,
    ExpectTextNotVisible,
    ExpectTodoCount,
    ExpectUrlContains,
    ExpandSidebarGroup,
    FillField,
    FillRichText,
    LoginWithFields,
    MultiColumnRowMatch,
    PositionRowMatch,
    ReturnFromDetail,
    Search,
    SearchAndSelect,
    PressKey,
    SelectOption,
    TakeEvidenceScreenshot,
)
from .schemas import TestTask
from .runtime_capture_contract import runtime_capture_producer_index


HELPER_IMPORTS = (
    "loginWithFields",
    "clickMenuItem",
    "expandSidebarGroup",
    "clickSidebarItem",
    "clickTableRowAction",
    "expectModalOpen",
    "closeModal",
    "expectModalClosed",
    "takeEvidenceScreenshot",
    "captureActivePageFailureEvidence",
    "addTodo",
    "completeTodo",
    "expectTodoCount",
    "dismissObstructiveOverlays",
    "observePageWarnings",
    "clickTextAndMaybeSwitchPage",
    "clickPaginationPage",
    "expectActionCompleted",
    "expectPageOrPanelContains",
    "expectPageOrPanelNotContains",
    "returnFromDetail",
    "fillRichTextEditor",
    "searchByLabel",
    "searchAndSelectResult",
    "selectOptionByLabel",
    "createRunContext",
    "beginRunContextEvidenceWindow",
    "captureOrderNumber",
    "requireRunContextValue",
    "ensureExecutionContext",
)


SENSITIVE_TITLE_PATTERN = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_ -]?key|username|account|email|mail|"
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}|"
    r"\u5bc6\u7801|\u53e3\u4ee4|\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u624b\u673a\u53f7)"
)


def _ts_string(value: str) -> str:
    return dumps(value, ensure_ascii=False)


def _test_title(task: TestTask) -> str:
    if SENSITIVE_TITLE_PATTERN.search(task.instruction):
        return "generated deterministic web test"
    title = re.sub(r"\s+", " ", task.instruction.strip())[:40].strip()
    if re.search(r"(?i)password|passwd|pwd|secret|token|api[_ -]?key|密码|口令|账号|账户|邮箱|手机", title):
        return "generated deterministic web test"
    return title or "generated deterministic web test"


def _initial_url_expression(task: TestTask) -> str:
    if task.initial_url:
        return f"process.env.TEST_BASE_URL || {_ts_string(task.initial_url)}"
    return "process.env.TEST_BASE_URL!"


def _env_expression(env_name: str, fallback: str | None = None) -> str:
    if fallback:
        return f"process.env.{env_name} || {_ts_string(fallback)}"
    return f"process.env.{env_name} || ''"


def _effective_row_match(step: ClickTableRowAction) -> object | None:
    if step.row_match is not None:
        return step.row_match
    if step.serial and step.serial.strip():
        return ColumnValueRowMatch(
            type="column-value",
            column="序号",
            operator="equals",
            value=step.serial.strip(),
        )
    if step.row is not None:
        return PositionRowMatch(type="position", position=step.row)
    return None


def _row_match_value_expression(match: ColumnValueRowMatch | BusinessKeyRowMatch) -> str:
    if match.value_from_context:
        return f"requireRunContextValue(runContext, {_ts_string(match.value_from_context)})"
    return _ts_string(match.value or "")


def _render_row_match(match: object) -> tuple[list[str], bool]:
    if isinstance(match, PositionRowMatch):
        return (
            [
                "    rowMatch: {",
                '      type: "position",',
                f"      position: {match.position},",
                "    },",
            ],
            False,
        )
    if isinstance(match, (ColumnValueRowMatch, BusinessKeyRowMatch)):
        return (
            [
                "    rowMatch: {",
                f"      type: {_ts_string(match.type)},",
                f"      column: {_ts_string(match.column)},",
                f"      operator: {_ts_string(match.operator)},",
                f"      value: {_row_match_value_expression(match)},",
                "    },",
            ],
            bool(match.value_from_context),
        )
    if isinstance(match, MultiColumnRowMatch):
        lines = [
            "    rowMatch: {",
            '      type: "multi-column",',
            "      conditions: [",
        ]
        uses_context = False
        for condition in match.conditions:
            lines.extend(
                [
                    "        {",
                    f"          column: {_ts_string(condition.column)},",
                    f"          operator: {_ts_string(condition.operator)},",
                    f"          value: {_row_match_value_expression(condition)},",
                    "        },",
                ]
            )
            uses_context = uses_context or bool(condition.value_from_context)
        lines.extend(["      ],", "    },"])
        return lines, uses_context
    raise TypeError(f"Unsupported RowMatch: {type(match).__name__}")


def _render_step(step: object, page_var: str = "page") -> list[str]:
    if isinstance(step, LoginWithFields):
        uses_security_code_login = bool(
            step.sms_code
            or step.sms_code_env
            or step.otp
            or step.otp_env
            or step.mfa_code
            or step.mfa_code_env
        )
        username_env = step.username_env
        if (
            uses_security_code_login
            and username_env == "TEST_USERNAME"
            and step.username
            and re.fullmatch(r"1[3-9]\d{9}", step.username.strip())
        ):
            username_env = "TEST_PHONE"
        include_password = bool(step.password) or step.password_env != "TEST_PASSWORD" or not uses_security_code_login
        lines = [
            f"  {page_var} = await loginWithFields({page_var}, {{",
            f"    username: {_env_expression(username_env)},",
        ]
        if include_password:
            lines.append(f"    password: {_env_expression(step.password_env)},")
        captcha_env = step.captcha_env or env_name_from_placeholder(step.captcha)
        if captcha_env or step.captcha is not None:
            lines.append(f"    captcha: {_env_expression(captcha_env or 'TEST_CAPTCHA')},")
        sms_code_env = step.sms_code_env or env_name_from_placeholder(step.sms_code)
        if sms_code_env or step.sms_code is not None:
            lines.append(f"    smsCode: {_env_expression(sms_code_env or 'TEST_SMS_CODE')},")
        otp_env = step.otp_env or env_name_from_placeholder(step.otp)
        if otp_env or step.otp is not None:
            lines.append(f"    otp: {_env_expression(otp_env or 'TEST_OTP')},")
        mfa_code_env = step.mfa_code_env or env_name_from_placeholder(step.mfa_code)
        if mfa_code_env or step.mfa_code is not None:
            lines.append(f"    mfaCode: {_env_expression(mfa_code_env or 'TEST_MFA_CODE')},")
        lines.append("  });")
        return lines

    if isinstance(step, ClickMenuItem):
        return [f"  await clickMenuItem({page_var}, {_ts_string(step.text)});"]

    if isinstance(step, ExpandSidebarGroup):
        lines = [
            f"  await expandSidebarGroup({page_var}, {{",
            f"    name: {_ts_string(step.text)},",
            f"    preferredRole: {_ts_string(step.preferred_role)},",
            f"    exact: {str(step.exact).lower()},",
            f"    scope: {_ts_string(step.scope)},",
        ]
        if step.expected_child:
            lines.append(f"    expectedChild: {_ts_string(step.expected_child)},")
        lines.append("  });")
        return lines

    if isinstance(step, ClickSidebarItem):
        lines = [
            f"  await clickSidebarItem({page_var}, {{",
            f"    name: {_ts_string(step.text)},",
            f"    preferredRole: {_ts_string(step.preferred_role)},",
            f"    exact: {str(step.exact).lower()},",
            f"    scope: {_ts_string(step.scope)},",
        ]
        if step.parent_name:
            lines.append(f"    parentName: {_ts_string(step.parent_name)},")
        if step.expected_url_contains:
            lines.append(f"    expectedUrlContains: {_ts_string(step.expected_url_contains)},")
        if step.expected_text:
            lines.append(f"    expectedText: {_ts_string(step.expected_text)},")
        lines.append("  });")
        return lines

    if isinstance(step, ClickTableRowAction):
        lines = [
            f"  {page_var} = await clickTableRowAction({page_var}, {{",
        ]
        if step.action_text:
            lines.append(f"    actionText: {_ts_string(step.action_text)},")
        if step.action_semantic:
            lines.append(f"    actionSemantic: {_ts_string(step.action_semantic)},")
        if step.accepted_action_names:
            names = ", ".join(_ts_string(name) for name in step.accepted_action_names)
            lines.append(f"    acceptedActionNames: [{names}],")
        row_match = _effective_row_match(step)
        uses_row_match_context = False
        if row_match is not None:
            row_match_lines, uses_row_match_context = _render_row_match(row_match)
            lines.extend(row_match_lines)
        else:
            if step.row_text:
                lines.append(f"    rowText: {_ts_string(step.row_text)},")
            if step.row_text_from_context:
                lines.append(
                    "    rowText: requireRunContextValue(runContext, "
                    f"{_ts_string(step.row_text_from_context)}),"
                )
        if step.row_text_from_context or uses_row_match_context:
            lines.append("    runContext,")
        if step.column_hint:
            lines.append(f"    columnHint: {_ts_string(step.column_hint)},")
        if step.table_hint:
            lines.append(f"    tableHint: {_ts_string(step.table_hint)},")
        lines.append("  });")
        postconditions = [*_literal_expressions(step.postcondition_texts)]
        postconditions.extend(
            f"requireRunContextValue(runContext, {_ts_string(key)})"
            for key in step.postcondition_from_context
        )
        if postconditions:
            lines.append(
                f"  await expectPageOrPanelContains({page_var}, [{', '.join(postconditions)}]);"
            )
        return lines

    if isinstance(step, CaptureOrderNumber):
        lines = [
            f"  await captureOrderNumber({page_var}, runContext, {{",
            f"    label: {_ts_string(step.label)},",
            f"    contextKey: {_ts_string(step.context_key)},",
        ]
        if step.pattern:
            lines.append(f"    pattern: new RegExp({_ts_string(step.pattern)}),")
        if step.source_type:
            lines.append(f"    sourceType: {_ts_string(step.source_type)},")
        if step.source_ref:
            lines.append(f"    sourceRef: {_ts_string(step.source_ref)},")
        if step.evidence_ref:
            lines.append(f"    evidenceRef: {_ts_string(step.evidence_ref)},")
        lines.append("  });")
        return lines

    if isinstance(step, ExpectModalOpen):
        return [
            f"  await expectModalOpen({page_var}, {{",
            f"    title: {_ts_string(step.title)},",
            "  });",
        ]

    if isinstance(step, CloseModal):
        if step.title:
            return [
                f"  await closeModal({page_var}, {{",
                f"    title: {_ts_string(step.title)},",
                "  });",
            ]
        return [f"  await closeModal({page_var});"]

    if isinstance(step, ExpectModalClosed):
        if step.title:
            return [
                f"  await expectModalClosed({page_var}, {{",
                f"    title: {_ts_string(step.title)},",
                "  });",
            ]
        return [f"  await expectModalClosed({page_var});"]

    if isinstance(step, ReturnFromDetail):
        lines = [f"  {page_var} = await returnFromDetail({page_var}, {{"]
        if step.title:
            lines.append(f"    title: {_ts_string(step.title)},")
        if step.timeout:
            lines.append(f"    timeout: {step.timeout},")
        lines.append("  });")
        return lines


    if isinstance(step, TakeEvidenceScreenshot):
        return [f"  await takeEvidenceScreenshot({page_var}, {_ts_string(step.name)});"]

    if isinstance(step, FillField):
        value_env = (
            step.value_env
            or env_name_from_placeholder(step.value)
            or (None if step.allow_empty else credential_env_name_for_field(step.label))
        )
        value_expr = _env_expression(value_env) if value_env else _ts_string(step.value or "")
        lines = [
            "  {",
            f"    const businessField = {page_var}",
            f"      .getByLabel({_ts_string(step.label)})",
            f"      .or({page_var}.getByPlaceholder({_ts_string(step.label)}))",
            "      .first();",
            f"    await businessField.fill({value_expr});",
            f"    await expect(businessField).toHaveValue({value_expr});",
            "  }",
        ]
        return lines

    if isinstance(step, Search):
        value_expr = (
            f"requireRunContextValue(runContext, {_ts_string(step.value_from_context)})"
            if step.value_from_context
            else _ts_string(step.value or "")
        )
        lines = [
            f"  await searchByLabel({page_var}, {{",
            f"    label: {_ts_string(step.label)},",
            f"    value: {value_expr},",
        ]
        if step.expected_result:
            lines.append(f"    expectedResult: {_ts_string(step.expected_result)},")
        lines.append("  });")
        return lines

    if isinstance(step, SearchAndSelect):
        lines = [
            f"  {page_var} = await searchAndSelectResult({page_var}, {{",
            f"    label: {_ts_string(step.label)},",
            f"    value: {_ts_string(step.value)},",
            f"    resultText: {_ts_string(step.result_text)},",
        ]
        if step.timeout:
            lines.append(f"    timeout: {step.timeout},")
        lines.append("  });")
        return lines

    if isinstance(step, SelectOption):
        return [
            f"  await selectOptionByLabel({page_var}, {{",
            f"    label: {_ts_string(step.label)},",
            f"    option: {_ts_string(step.option)},",
            "  });",
        ]

    if isinstance(step, FillRichText):
        value_expr = _env_expression(step.value_env, step.value) if step.value_env else _ts_string(step.value or "")
        lines = [
            f"  await fillRichTextEditor({page_var}, {{",
            f"    value: {value_expr},",
        ]
        if step.label:
            lines.append(f"    label: {_ts_string(step.label)},")
        lines.append("  });")
        return lines

    if isinstance(step, AddTodo):
        return [f"  await addTodo({page_var}, {_ts_string(step.text)});"]

    if isinstance(step, CompleteTodo):
        return [f"  await completeTodo({page_var}, {_ts_string(step.text)});"]

    if isinstance(step, ExpectTodoCount):
        return [f"  await expectTodoCount({page_var}, {step.count});"]

    if isinstance(step, ClickText):
        if step.scope_text:
            lines = [
                f"  {page_var} = await clickTextAndMaybeSwitchPage({page_var}, {_ts_string(step.text)}, {{",
                f"    scopeText: {_ts_string(step.scope_text)},",
            ]
            if step.allow_any:
                lines.append("    allowAny: true,")
            lines.append("  });")
            return lines
        return [f"  {page_var} = await clickTextAndMaybeSwitchPage({page_var}, {_ts_string(step.text)});"]

    if isinstance(step, ClickPaginationPage):
        options = f", {{ timeout: {step.timeout} }}" if step.timeout else ""
        return [f"  await clickPaginationPage({page_var}, {step.page}{options});"]

    if isinstance(step, PressKey):
        return [f"  await {page_var}.keyboard.press({_ts_string(step.key)});"]

    if isinstance(step, ExpectTextVisible):
        return [f"  await expectPageOrPanelContains({page_var}, {_ts_string(step.text)});"]

    if isinstance(step, ExpectTextNotVisible):
        texts = ", ".join(_ts_string(text) for text in step.texts)
        if step.timeout:
            return [
                f"  await expectPageOrPanelNotContains({page_var}, [{texts}], {{",
                f"    timeout: {step.timeout},",
                "  });",
            ]
        return [f"  await expectPageOrPanelNotContains({page_var}, [{texts}]);"]

    if isinstance(step, ExpectAnyTextVisible):
        if _is_action_completion_texts(step.texts):
            texts = ", ".join(_ts_string(text) for text in step.texts)
            return [
                f"  await expectActionCompleted({page_var}, {{",
                f"    successTexts: [{texts}],",
                "  });",
            ]
        pattern = "|".join(re.escape(text) for text in step.texts)
        return [f"  await expectPageOrPanelContains({page_var}, new RegExp({_ts_string(pattern)}));"]

    if isinstance(step, ExpectPageOrPanelContains):
        texts = ", ".join(_ts_string(text) for text in step.texts)
        if step.timeout:
            return [
                f"  await expectPageOrPanelContains({page_var}, [{texts}], {{",
                f"    timeout: {step.timeout},",
                "  });",
            ]
        return [f"  await expectPageOrPanelContains({page_var}, [{texts}]);"]

    if isinstance(step, ExpectPageInteractive):
        return [
            f"  await {page_var}.waitForFunction(() => document.readyState === 'interactive' || document.readyState === 'complete');",
            f"  await expect({page_var}.locator('body')).toBeVisible();",
            f"  await expect({page_var}.locator(",
            "    'a[href]:visible, button:visible, input:visible, textarea:visible, select:visible, '",
            "      + '[role=\"button\"]:visible, [tabindex]:not([tabindex=\"-1\"]):visible',",
            "  ).first()).toBeVisible({ timeout: 15000 });",
        ]

    if isinstance(step, ExpectUrlContains):
        return [f"  await expect({page_var}).toHaveURL(new RegExp({_ts_string(re.escape(step.text))}));"]

    raise TypeError(f"Unsupported Action DSL step: {type(step).__name__}")


def _should_dismiss_before_step(step: object) -> bool:
    if isinstance(step, ExpectAnyTextVisible) and _is_action_completion_texts(step.texts):
        return False
    if isinstance(step, (CloseModal, ExpectModalClosed, ReturnFromDetail)):
        return False
    return not isinstance(step, (ExpectUrlContains, ExpectTextNotVisible))


def _literal_expressions(values: list[str]) -> list[str]:
    return [_ts_string(value) for value in values if value.strip()]


def _is_action_completion_texts(texts: list[str]) -> bool:
    combined = "\n".join(texts).lower()
    markers = (
        "save",
        "saved",
        "success",
        "done",
        "submit",
        "submitted",
        "\u4fdd\u5b58",
        "\u5df2\u4fdd\u5b58",
        "\u6210\u529f",
        "\u5b58\u8349\u7a3f",
        "\u63d0\u4ea4",
        "\u5b8c\u6210",
    )
    return any(marker in combined for marker in markers)


def _is_click_target(step: object, text: str) -> bool:
    return isinstance(step, (ClickMenuItem, ExpandSidebarGroup, ClickSidebarItem, ClickText)) and step.text == text


def _should_skip_pre_action_expect(step: object, following_steps: list[object]) -> bool:
    if not isinstance(step, ExpectTextVisible):
        return False
    return any(_is_click_target(candidate, step.text) for candidate in following_steps[:3])


_PORTAL_TARGET_PATTERN = re.compile(
    r"portal|workspace|workbench|tenant|organization|(?:门户|工作区|工作台|租户|组织)$",
    flags=re.I,
)


def _portal_name_from_plan(
    task: TestTask,
    action_plan: ActionPlan,
    planner_context: str = "",
) -> str:
    for step in action_plan.steps:
        if not isinstance(step, (ClickMenuItem, ClickSidebarItem, ClickText)):
            continue
        text = str(getattr(step, "text", "") or "").strip()
        if text and _PORTAL_TARGET_PATTERN.search(text):
            return text

    instruction = re.sub(
        r"\s+",
        " ",
        "\n".join(
            value
            for value in (
                task.instruction or "",
                planner_context or "",
                "\n".join(action_plan.notes),
            )
            if value.strip()
        ),
    )
    patterns = (
        r"(?:进入|选择|点击|打开|切换到|前往)\s*[‘’“”\"']?(?P<name>[\u4e00-\u9fffA-Za-z0-9 _-]{1,30}?(?:门户|工作区|工作台|租户|组织))",
        r"(?:enter|choose|select|open|switch\s+to|go\s+to)\s+(?:the\s+)?(?P<name>[A-Za-z0-9 _-]{1,48}?(?:portal|workspace|workbench|tenant|organization))",
    )
    for pattern in patterns:
        match = re.search(pattern, instruction, flags=re.I)
        if match:
            return re.sub(r"\s+", " ", match.group("name")).strip(" ‘_’“”\"'")
    return ""


def _is_portal_selection_step(step: object, portal_name: str) -> bool:
    if not portal_name or not isinstance(step, (ClickMenuItem, ClickSidebarItem, ClickText)):
        return False
    return re.sub(r"\s+", " ", str(getattr(step, "text", "") or "")).strip().casefold() == portal_name.casefold()


def _guard_action(step: object) -> str:
    if isinstance(step, (Search, SearchAndSelect)):
        return "search"
    if isinstance(step, (ClickMenuItem, ExpandSidebarGroup, ClickSidebarItem)):
        return "menu"
    if isinstance(step, ClickTableRowAction):
        return "table"
    if isinstance(
        step,
        (ClickText, ClickPaginationPage, SelectOption, FillRichText, CaptureOrderNumber, AddTodo, CompleteTodo),
    ):
        return "business"
    return ""


def _safe_recovery_step(step: object, portal_name: str) -> dict[str, object] | None:
    if _is_portal_selection_step(step, portal_name):
        return None
    if isinstance(step, SearchAndSelect):
        payload: dict[str, object] = {
            "action": "search_and_select",
            "label": step.label,
            "value": step.value,
            "resultText": step.result_text,
        }
        if step.timeout:
            payload["timeout"] = step.timeout
        return payload
    if isinstance(step, ClickMenuItem):
        return {"action": "click_menu_item", "text": step.text}
    if isinstance(step, ExpandSidebarGroup):
        payload = {
            "action": "expand_sidebar_group",
            "text": step.text,
            "preferredRole": step.preferred_role,
            "exact": step.exact,
            "scope": step.scope,
        }
        if step.expected_child:
            payload["expectedChild"] = step.expected_child
        return payload
    if isinstance(step, ClickSidebarItem):
        payload = {
            "action": "click_sidebar_item",
            "text": step.text,
            "preferredRole": step.preferred_role,
            "exact": step.exact,
            "scope": step.scope,
        }
        if step.parent_name:
            payload["parentName"] = step.parent_name
        if step.expected_url_contains:
            payload["expectedUrlContains"] = step.expected_url_contains
        if step.expected_text:
            payload["expectedText"] = step.expected_text
        return payload
    return None


def _render_execution_context_guard(
    step: object,
    *,
    portal_name: str,
    recovery_path: list[dict[str, object]],
) -> list[str]:
    action = _guard_action(step)
    if not action or _is_portal_selection_step(step, portal_name):
        return []
    lines = [
        "  activePage = await ensureExecutionContext(activePage, {",
        f"    action: {_ts_string(action)},",
    ]
    if portal_name:
        lines.append(f"    portalName: {_ts_string(portal_name)},")
    if isinstance(step, (Search, SearchAndSelect)):
        lines.append(f"    searchLabel: {_ts_string(step.label)},")
    if isinstance(step, (ClickMenuItem, ExpandSidebarGroup, ClickSidebarItem)):
        lines.append(f"    targetName: {_ts_string(step.text)},")
    if isinstance(step, ClickTableRowAction) and step.table_hint:
        lines.append(f"    tableHint: {_ts_string(step.table_hint)},")
    if recovery_path:
        lines.append(f"    recoveryPath: {dumps(recovery_path, ensure_ascii=False)},")
    lines.append("  });")
    return lines


def render_playwright_test(
    task: TestTask,
    action_plan: ActionPlan,
    *,
    planner_context: str = "",
) -> str:
    """Create a complete deterministic Playwright Test file."""

    ensure_final_action_plan_valid(action_plan)

    import_line = "import { test, expect } from '@playwright/test';"

    lines = [
        import_line,
        "import {",
        *[f"  {name}," for name in HELPER_IMPORTS],
        "} from '../helpers';",
        "",
        f"test({_ts_string(_test_title(task))}, async ({{ page }}, testInfo) => {{",
        "  const testTimeoutMs = Number(process.env.PLAYWRIGHT_TEST_TIMEOUT_MS || 120000);",
        "  test.setTimeout(Number(process.env.PLAYWRIGHT_TEST_TIMEOUT_MS || 120000));",
        "  (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs = Date.now() + testTimeoutMs;",
        "  let activePage = page;",
        "  const runContext = createRunContext(activePage);",
        "  try {",
        f"    await activePage.goto({_initial_url_expression(task)});",
        "    await observePageWarnings(activePage);",
        "    await dismissObstructiveOverlays(activePage);",
        "",
    ]
    portal_name = _portal_name_from_plan(task, action_plan, planner_context)
    recovery_path: list[dict[str, object]] = []
    capture_producer_index = runtime_capture_producer_index(action_plan)
    for index, step in enumerate(action_plan.steps):
        if _should_skip_pre_action_expect(step, action_plan.steps[index + 1 :]):
            continue
        if _should_dismiss_before_step(step):
            lines.append("    await dismissObstructiveOverlays(activePage);")
        guard_lines = _render_execution_context_guard(
            step,
            portal_name=portal_name,
            recovery_path=recovery_path,
        )
        lines.extend(f"  {line}" if line else line for line in guard_lines)
        if capture_producer_index == index:
            lines.append("    beginRunContextEvidenceWindow(runContext);")
        lines.extend(f"  {line}" if line else line for line in _render_step(step, "activePage"))
        lines.append("    await observePageWarnings(activePage);")
        lines.append("")
        recovery_step = _safe_recovery_step(step, portal_name)
        if recovery_step is not None:
            recovery_path.append(recovery_step)
    if lines[-1] == "":
        lines.pop()
    lines.extend(
        [
            "  } catch (error) {",
            "    await captureActivePageFailureEvidence(activePage, testInfo, error);",
            "    throw error;",
            "  }",
            "});",
        ]
    )
    return "\n".join(lines).strip() + "\n"
