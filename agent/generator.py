"""Generator Agent for converting an approved test plan into deterministic Playwright code."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from langchain_core.messages import HumanMessage, SystemMessage

from .action_models import (
    ActionPlan,
    ColumnValueRowMatch,
    ClickPaginationPage,
    ClickTableRowAction,
    ClickText,
    CloseModal,
    ExpectAnyTextVisible,
    ExpectModalClosed,
    ExpectModalOpen,
    ExpectPageOrPanelContains,
    ExpectPageInteractive,
    ExpectTextVisible,
    ExpectTextNotVisible,
    ExpectUrlContains,
    FillField,
    FillRichText,
    LoginWithFields,
    PositionRowMatch,
    Search,
    SearchAndSelect,
    SelectOption,
    TakeEvidenceScreenshot,
)
from .action_codegen import render_playwright_test
from .action_schema import (
    action_plan_metadata,
    action_plan_to_json,
    extract_json_candidate,
    normalize_runtime_action_plan,
    parse_action_plan_json,
)
from .capabilities import (
    analyze_plan_capabilities,
    capability_analysis_markdown,
    capability_contract_markdown,
    supported_action_names,
)
from .context_budget import (
    ContextBudgetResult,
    build_generator_context,
    compact_previous_output,
    compact_runner_failure,
    context_budget_step,
)
from .business_data_contract import (
    evidence_for_field,
    field_explicitly_allows_empty,
    field_is_search_or_filter,
    field_requires_existing_value,
)
from .detail_contract import normalize_detail_presentation_actions
from .env_vars import env_name_from_placeholder
from .generator_risk import (
    analyze_generator_risks,
    format_blocking_risk_error,
    risk_summary,
)
from .runner import run_playwright_runner, validate_generated_code_for_runner, validate_generated_code_syntax_for_runner
from .runtime_capture_contract import ensure_runtime_capture_contract
from .safety import redact_sensitive_text, security_challenges_allowed
from .schemas import GeneratedTestResult, RunnerResult, TestTask
from .service_schemas import RecoveryDossier

GENERATOR_SYSTEM_PROMPT = """You are the Generator Agent in a Playwright testing workflow.

Your job is to convert the human-approved Markdown test plan into a deterministic Action DSL.

Rules:
- Generate JSON Action DSL only. Do not generate TypeScript code.
- Do not execute the test.
- Do not call browser tools.
- Do not include Playwright MCP snapshot refs, CSS selectors, XPath, DOM paths, or element positions.
- LLM decides what the user wants to do; deterministic helpers decide which element is clicked.
- Treat the Planner section "Generator-Compatible Action Outline" as the primary executable contract. Page Observations are context only.
- Never add login_with_fields solely because runtime credentials are available. Emit it only when the Planner's Generator-Compatible Action Outline explicitly includes login_with_fields.
- Capability gaps are advisory only. Do not refuse generation because a plan mentions unsupported or environment-blocked capabilities. Generate the best helper-based DSL you can from supported actions, and keep any unresolved gap visible in notes.
- Use table/menu/modal actions for complex UI. Do not express table row actions as generic click_text.
- Use click_pagination_page for a requested numbered page transition; pagination is not a menu and must not use click_menu_item.
- Prefer expand_sidebar_group, click_sidebar_item, click_table_row_action, and other deterministic helpers for common actions. click_text is a last resort only when no stable role/label/testid or more specific helper exists.
- When an expanded sidebar parent and its child have the same exact visible label, preserve that label verbatim for both steps. Emit expand_sidebar_group with expectedChild equal to that label, then click_sidebar_item with parentName equal to that label. parentName scopes the child to the expanded parent group; never invent a suffix such as "管理".
- Repeated-list click_text actions remain fail-closed by default. scopeText must be one short semantic card/region label exactly visible on the page, such as "消息列表" or "Pending orders". Never append a row title, record text, notification body, or sentence to the region label.
- Set allowAny:true only when the original requirement or Planner explicitly permits any one matching item, and only together with a non-empty observed scopeText. Never add allowAny merely to silence locator ambiguity.
- Preserve Planner semantic target, scope, postcondition, and business-variable requirements in DSL helper parameters.
- When safe Planner exploration cannot perform a requested create/submit action, the deterministic normalizer may use the runtime capture contract `sourceType=network-response; sourceRef=runtime-observed:current-run-create-response; evidenceRef=runtime-observed:response-body-order-field`. This is a strategy declaration, never a business value; Runner must prove a unique response field from this run and fail closed otherwise.
- A dynamic business object created in this run must use a stable identifier. Only emit capture_order_number when Planner evidence names a concrete producer: sourceType (network-response, page-result, table-delta, receipt, or explicit-dom), sourceRef, and evidenceRef. A label alone is not producer evidence. Consume the captured value through a business-key RowMatch/valueFromContext; never substitute a positional guess.
- Existing business data is a field-agnostic contract. When a step asks for a known/existing/已有 value (ID, number, name, code, or any other field), use the exact non-empty value from Planner's `EXISTING_VALUE field="..."; value="..."; source="..."; evidence="..."` record. For fill/search/select fields and literal column/business-key rowMatch conditions, set valueSource to `planner-observed` and copy evidenceRef. Never replace an existing-value requirement with valueEnv, `process.env`, an empty string, a semantic placeholder, or a guessed literal.
- For an existing-value search/filter, expectedResult must be the same value that is entered, so Runner verifies both the field value and the matching result. If Planner has no matching EXISTING_VALUE record, return TEST_DATA_REQUIRED instead of generating a runnable action.
- Empty values are valid according to the per-field case meaning. When the same field explicitly says empty/blank/clear/留空/清空, emit value:"" with allowEmpty:true; that explicit empty requirement takes precedence for that field. Do not apply one field's empty requirement to another field in the same case.
- Table actions must use structured rowMatch when the target column or position is known. Legacy serial means column-value on the visible "序号" column with operator "equals"; it is not a DOM position and not whole-row text.
- Use a position RowMatch only when the Planner or original user explicitly requests the Nth visible record (for example "第 6 条" or "the sixth row"). Do not use first/last/nth or position merely to silence ambiguity.
- For view/detail row actions, use actionSemantic "view-detail" plus acceptedActionNames when appropriate. The helper resolves aliases only inside the unique target row and rejects multiple candidates.
- Every key menu/table click must carry a supported embedded postcondition (`expectedUrlContains`, `expectedText`, `postconditionTexts`, or `postconditionFromContext`) or be immediately followed by an explicit assertion action. Do not invent a generic `postcondition` field.
- After navigation, prefer an observed URL plus a unique business-page marker. Do not repeat the clicked menu/page name as expect_text_visible when that same label can also appear in a sidebar, breadcrumb, or tab (for example "统一订单").
- Use expectActionCompleted for save/submit outcomes and expect_page_or_panel_contains for unique page/panel business content. Never generate page.getByText/activePage.getByText with fuzzy global matching for an assertion or wait, and never add first/last/nth to hide strict-mode ambiguity.
- The generated DSL and rendered code are checked by G001-G013, including existing-business-value provenance and rejection of content-derived scopeText that concatenates a region label with row or body text.
- For credentials and verification codes, prefer environment variables unless the user/test goal explicitly provides a test phone, account, password, captcha, SMS code, OTP, or MFA code. If explicit test values are provided, include them as literals so the generated test can run without .env.
- Do not turn Planner page observations into brittle pre-action expect_text_visible steps.
- For a goal that only asks whether a URL/page loads, is reachable, or is interactive, use expect_page_interactive. Do not invent fill/search/click actions to demonstrate interactivity.
- Do not turn rotating news, hot-search items, recommendations, timestamps, counts, or other dynamic page observations into required assertions unless the original user goal explicitly named them.
- Accessible names or placeholders derived from rotating suggestions, hot-search terms, recommendations, or other changing content are observation evidence, not stable locator labels.
- For a requested search action, use a stable semantic label such as "search", "keyword", or "query", or a stable visible field label/placeholder explicitly identified by Planner. Never use a rotating suggestion/hot-search phrase or descriptive prose such as "current visible search textbox" as search.label.
- Original user scope overrides an over-eager Planner outline: do not execute interactions that the user never requested.
- Use expect_text_visible only for user-requested business assertions, not for cosmetic page titles observed during planning.
- Use expect_text_not_visible only for explicit negative Requirement/Expected Result literals. Never turn wording such as "未出现 X" or "must not show X" into a positive visibility assertion.
- For a requested detail/view action, an explicitly observed detail page title or visible detail body is a business postcondition; an observed detail URL fragment may be used as a supplementary postcondition. Never put the clicked control label (查看详情/查看/详情/View details) into the detail content assertion.
- Literal assertion fields must contain real page text. Never emit variable-like placeholders such as knownMessageText, expectedText, sampleValue, {{value}}, ${value}, or <value>. If the case omits a requested concrete record value, use a stable value that is explicitly present in Planner evidence; if no reliable value exists, state TEST_DATA_REQUIRED instead of inventing a literal.
- Do not invent URL assertions from business labels. For example, do not infer "/portal" from "政务门户", "/dashboard" from "工作台", or "/home" from "首页".
- Use expect_url_contains only when the approved plan explicitly contains the exact observed URL fragment from Planner evidence or platform generation context.
- If the plan only says "进入政务门户" but does not provide an observed URL, assert stable visible page text instead of guessing an English URL path.
- Do not invent page assertion texts such as "政务门户主工作区", "Dashboard Tiles", or "导航菜单" unless those exact texts were observed by Planner or requested by the user.
- For login flows, usually start with login_with_fields after page.goto; do not require a specific marketing/title text before filling fields.
- A visible portal, tenant, workspace, organization, or account chooser is a valid post-login intermediate state even when the URL still contains `/login` and the login DOM remains mounted. Emit the requested/observed destination click immediately after login_with_fields and before URL or downstream business assertions.
- Never model login success solely as "URL no longer contains /login". Prefer the observed post-login choice surface or stable business content; if a choice surface is present, select it first.
- If a fixed literal captcha is required, put it inside login_with_fields as "captcha".
- For mobile/phone SMS verification-code login, put the code inside login_with_fields as "smsCode" or "smsCodeEnv"; do not use "captcha" for SMS codes and do not include password/passwordEnv unless the approved plan explicitly requires password login.
- If the plan says captcha comes from TEST_CAPTCHA or another environment variable, use "captchaEnv":"TEST_CAPTCHA"; do not put "${TEST_CAPTCHA}" or "TEST_CAPTCHA" in "captcha".
- Do not emit a separate fill_field for captcha after login_with_fields.
- For rich text editors, email bodies, contenteditable areas, or iframe editor bodies, use fill_rich_text instead of fill_field.
- For dropdown/select/combobox fields such as "景点 下拉选择 花海世界", use select_option with the field label and desired option. Do not emit click_text for the field label followed by click_text for the option.
- For a keyword/search box, use search with its observed label and keyword. Do not emit fill_field followed by click_text("搜索") or click_text("查询"); the shared search capability handles type-ahead results, a scoped submit control, and Enter.
- If the requested flow says to search and then click/select/open a named result, use one search_and_select action with label, value, and resultText. Do not stop after search merely because the result text became visible, and do not continue to downstream assertions until the result click causes a verified page/tab/content change.
- In the previous rule, "observed label" means an observed stable semantic label; it explicitly excludes rotating content-derived accessible names and Planner descriptive prose.
- To close an opened modal/dialog/drawer, use close_modal followed by expect_modal_closed. Do not use click_text("关闭") for icon-only close buttons.
- For expect_modal_open/close_modal/expect_modal_closed, title means the dialog title such as "查看"; do not use table row business content such as a place name as the modal title. Assert business content separately with expect_any_text_visible or expect_text_visible.
- For "详情", "查看", "查看详情", order details, or status detail checks where the result may be a page, tab, dialog, or drawer, use expect_page_or_panel_contains with stable business texts. Do not assume the details content must be inside .el-dialog, .el-drawer, or role=dialog.
- Detail/view outcomes are shape-agnostic by default: use expect_page_or_panel_contains for full pages, selected tabs/tabpanels, new pages, modals, and drawers. Only preserve expect_modal_open when the user explicitly tests the presentation shape itself.
- If the requirement asks to leave/close a shape-agnostic detail view, use return_from_detail instead of close_modal/expect_modal_closed.
- The deterministic code renderer automatically calls dismissObstructiveOverlays(page) around generated steps to close assistant/customer-service/guide overlays. Do not add a separate DSL step for that.
- The deterministic code renderer also makes click_text switch to a newly opened page/tab when the clicked app entry opens one. Do not add manual page-switching code.
- For "print", "出票并打印", or ticket-printing buttons, use click_text with the visible business button label. The shared click helper handles print behavior according to Runner print-mode configuration; do not generate code that clicks Chrome/OS print preview UI.
- Do not invent credentials, codes, or production-only actions. State-changing or destructive operations are allowed only when the approved plan explicitly asks for them; do not add unrelated destructive actions.
- Never output "<redacted>", "[redacted]", "***", or any redacted placeholder as an executable credential, captcha, SMS code, or test value.
- If credentials are not explicitly available, use usernameEnv/passwordEnv/captchaEnv/smsCodeEnv instead of redacted literals.
- Action DSL must be executable; redaction is only for reports and UI display.

Supported action objects:
- {"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD","captcha":"1"}
- {"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD","captchaEnv":"TEST_CAPTCHA"}
- {"action":"login_with_fields","username":"13800138000","smsCode":"123456"}
- {"action":"login_with_fields","username":"13800138000","smsCodeEnv":"TEST_SMS_CODE","otpEnv":"TEST_OTP","mfaCodeEnv":"TEST_MFA_CODE"}
- {"action":"click_menu_item","text":"..."}
- {"action":"expand_sidebar_group","text":"订单","preferredRole":"menuitem","exact":true,"scope":"sidebar","expectedChild":"统一订单"}
- {"action":"click_sidebar_item","text":"统一订单","preferredRole":"menuitem","exact":true,"scope":"sidebar","expectedUrlContains":"unified-order"}
- {"action":"expand_sidebar_group","text":"投诉建议","preferredRole":"menuitem","exact":true,"scope":"sidebar","expectedChild":"投诉建议"} followed by {"action":"click_sidebar_item","text":"投诉建议","parentName":"投诉建议","preferredRole":"menuitem","exact":true,"scope":"sidebar"} when a parent and child use the same observed label.
- {"action":"capture_order_number","label":"订单号","contextKey":"createdOrderNumber","sourceType":"network-response","sourceRef":"POST /api/orders -> data.orderNo","evidenceRef":"Planner observed response body field data.orderNo"} only after the concrete source was observed. Do not create this action from a guessed label.
- {"action":"click_table_row_action","tableHint":"统一订单","rowMatch":{"type":"business-key","column":"订单号","operator":"equals","valueFromContext":"createdOrderNumber"},"actionSemantic":"view-detail","acceptedActionNames":["详情","查看详情","查看"],"columnHint":"操作","postconditionFromContext":["createdOrderNumber"]} for a row created in this run.
- {"action":"click_table_row_action","tableHint":"统一订单","rowMatch":{"type":"column-value","column":"序号","operator":"equals","value":"6","valueSource":"planner-observed","evidenceRef":"Planner snapshot: 序号列值 6"},"actionSemantic":"view-detail","columnHint":"操作","postconditionTexts":["订单详情"]} when the user explicitly requests observed serial 6.
- {"action":"click_table_row_action","tableHint":"...","rowMatch":{"type":"multi-column","conditions":[{"type":"column-value","column":"状态","operator":"equals","value":"已退款","valueSource":"planner-observed","evidenceRef":"Planner snapshot: 状态列"},{"type":"column-value","column":"手机号","operator":"equals","value":"13800138000","valueSource":"planner-observed","evidenceRef":"Planner snapshot: 手机号列"}]},"actionText":"查看","columnHint":"操作","postconditionTexts":["退款详情"]} for a multi-column existing-row match.
- {"action":"click_table_row_action","tableHint":"...","rowMatch":{"type":"position","position":1},"actionText":"查看","columnHint":"操作"} only when the plan explicitly asks for the first visible record by position.
- {"action":"expect_modal_open","title":"查看"}
- {"action":"close_modal","title":"查看"}
- {"action":"expect_modal_closed","title":"查看"}
- {"action":"take_evidence_screenshot","name":"final-view-dialog.png"}
- {"action":"fill_field","label":"姓名","value":"张三","valueSource":"planner-observed","evidenceRef":"current customer table, 姓名 column"} for a case that requires an existing name.
- {"action":"fill_field","label":"备注","value":"","allowEmpty":true} only when that field is explicitly required to be empty/cleared.
- {"action":"fill_field","label":"...","value":"..."} or {"action":"fill_field","label":"...","valueEnv":"TEST_VALUE"} for ordinary non-existing-value inputs; valueEnv must not stand in for an existing business record.
- {"action":"search","label":"输入关键字进行搜索","value":"乡村文旅"}
- {"action":"search","label":"申请单编号","value":"AP-20260731-001","valueSource":"planner-observed","evidenceRef":"current application table, 申请单编号 column","expectedResult":"AP-20260731-001"} for an existing-value filter.
- {"action":"search","label":"订单号","valueFromContext":"createdOrderNumber"}
- {"action":"search_and_select","label":"输入关键字进行搜索","value":"乡村文旅","resultText":"乡村文旅"}
- {"action":"select_option","label":"景点","option":"花海世界"} for dropdown/select/combobox fields.
- {"action":"fill_rich_text","label":"正文","value":"..."} for email bodies, rich text editors, contenteditable regions, or iframe editor bodies.
- {"action":"add_todo","text":"牛奶"}
- {"action":"complete_todo","text":"牛奶"}
- {"action":"expect_todo_count","count":0}
- {"action":"click_text","text":"..."}
- {"action":"click_pagination_page","page":2}
- {"action":"click_text","text":"查看","scopeText":"消息列表","allowAny":true} only when the requirement explicitly permits any one item from that observed semantic region.
- {"action":"press_key","key":"Enter"}
- {"action":"expect_text_visible","text":"..."}
- {"action":"expect_text_not_visible","texts":["..."]}
- {"action":"expect_any_text_visible","texts":["保存成功","已保存","存草稿成功"]} for variable success toasts or messages.
- {"action":"expect_page_interactive"}
- {"action":"expect_page_or_panel_contains","texts":["订单基本信息","已退款"],"timeout":30000} after clicking details when the detail content may be a page, tab, dialog, or drawer.
- {"action":"return_from_detail","title":"Details","timeout":30000} after a shape-agnostic detail assertion when the plan asks to leave the detail view.
- {"action":"expect_url_contains","text":"..."}

Return one fenced ```json block with either an array of action objects or an object:
{"steps":[...],"notes":[...]}
"""


def _generator_capability_context(approved_plan: str) -> str:
    return "\n\n".join(
        [
            capability_contract_markdown(),
            capability_analysis_markdown(
                approved_plan,
                allow_security_challenges=security_challenges_allowed(),
            ),
            (
                "Generate Action DSL for this approved plan. The DSL must be schema-valid and must use "
                "the plan's Generator-Compatible Action Outline as the source of executable actions. "
                "Use click_table_row_action with structured rowMatch for row-level table operations. Treat serial as "
                "an exact match in the visible 序号 column; use position only for an explicit Nth-record requirement. Use expect_modal_open for dialog/drawer "
                "checks, close_modal plus expect_modal_closed for requested dialog/drawer closing, and "
                "expect_page_or_panel_contains for details/status assertions that may render as a page, tab, new page, dialog, or drawer, "
                "and return_from_detail when the approved flow must leave that detail view. "
                "Use take_evidence_screenshot for requested screenshots. For TodoMVC-style flows, "
                "use add_todo to add a todo, complete_todo to tick its checkbox, and expect_todo_count to "
                "verify remaining count. Do not use click_text to complete a todo item. When login leads to a "
                "portal/tenant/workspace chooser, preserve the observed destination click before any URL or business assertion. "
                "For repeated-list click_text actions, preserve an observed semantic scopeText; allowAny:true is permitted only "
                "when the original requirement or Planner explicitly authorizes any one matching item in that scope. scopeText "
                "must be one short label exactly visible on the page; never concatenate record titles or body text into it."
            ),
            "Supported action names from the registry:\n" + ", ".join(supported_action_names()),
        ]
    )


def _build_generator_context_result(
    task: TestTask,
    approved_plan: str,
    *,
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> ContextBudgetResult:
    return build_generator_context(
        task=task,
        approved_plan=approved_plan,
        setup_context=setup_context,
        generation_context=generation_context,
        capability_context=_generator_capability_context(approved_plan),
        recovery_dossier=recovery_dossier,
    )


def _build_generator_message(
    task: TestTask,
    approved_plan: str,
    *,
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> str:
    return _build_generator_context_result(
        task,
        approved_plan,
        setup_context=setup_context,
        generation_context=generation_context,
        recovery_dossier=recovery_dossier,
    ).rendered


def _same_initial_navigation(candidate: str, initial_url: str | None) -> bool:
    if not candidate.strip() or not str(initial_url or "").strip():
        return False
    left = urlsplit(candidate.strip())
    right = urlsplit(str(initial_url).strip())
    return (
        left.scheme.casefold(),
        left.netloc.casefold(),
        left.path.rstrip("/"),
        left.query,
        left.fragment,
    ) == (
        right.scheme.casefold(),
        right.netloc.casefold(),
        right.path.rstrip("/"),
        right.query,
        right.fragment,
    )


def _normalize_explorer_only_model_actions(
    raw_output: str,
    *,
    initial_url: str | None,
) -> tuple[str, list[str]]:
    """Drop safe Planner-only no-ops before Action DSL validation.

    A copied initial browser_navigate is redundant because generated code always
    starts with page.goto(initial_url); browser_snapshot is evidence only.  No
    other unknown action is normalized, and a non-initial navigation remains a
    validation error so business navigation cannot be silently deleted.
    """

    try:
        payload = json.loads(extract_json_candidate(raw_output))
    except (json.JSONDecodeError, TypeError, ValueError):
        return raw_output, []
    was_list = isinstance(payload, list)
    if was_list:
        steps = payload
        notes: list[Any] = []
    elif isinstance(payload, dict) and isinstance(payload.get("steps"), list):
        steps = payload["steps"]
        notes = list(payload.get("notes") or [])
    else:
        return raw_output, []

    retained: list[Any] = []
    removed: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            retained.append(step)
            continue
        action = str(step.get("action") or "")
        if action == "browser_snapshot":
            removed.append(action)
            continue
        if action == "browser_navigate" and _same_initial_navigation(
            str(step.get("url") or ""),
            initial_url,
        ):
            removed.append(action)
            continue
        retained.append(step)
    if not removed or not retained:
        return raw_output, []

    normalization_note = (
        "Generator normalizer removed Planner-only initial navigation/snapshot actions; "
        "Runner owns initial page.goto and snapshots are evidence."
    )
    if was_list:
        normalized: Any = {"steps": retained, "notes": [normalization_note]}
    else:
        normalized = {**payload, "steps": retained, "notes": [*notes, normalization_note]}
    return json.dumps(normalized, ensure_ascii=False), list(dict.fromkeys(removed))


def _build_repair_message(
    task: TestTask,
    approved_plan: str,
    raw_output: str,
    validation_error: str,
    *,
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> str:
    return "\n".join(
        [
            _build_generator_message(
                task,
                approved_plan,
                setup_context=setup_context,
                generation_context=generation_context,
                recovery_dossier=recovery_dossier,
            ),
            "",
            "The previous DSL was invalid. Return corrected JSON only.",
            "",
            "Validation error:",
            validation_error,
            "",
            "Previous output:",
            compact_previous_output(raw_output),
        ]
    )


def _build_risk_repair_message(
    task: TestTask,
    approved_plan: str,
    action_dsl: str,
    risk_error: str,
    *,
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> str:
    return "\n".join(
        [
            _build_generator_message(
                task,
                approved_plan,
                setup_context=setup_context,
                generation_context=generation_context,
                recovery_dossier=recovery_dossier,
            ),
            "",
            "The previous Action DSL rendered into a high-risk locator artifact. Repair the Action DSL only and return corrected JSON.",
            "Preserve the approved business intent. Prefer scoped semantic helpers, stable business context, and explicit postconditions.",
            "Do not silence the finding with first/last/nth, a fixed dynamic row/serial, a longer timeout, or a weaker assertion.",
            "",
            "G001-G013 validation error:",
            risk_error,
            "",
            "Previous Action DSL:",
            compact_previous_output(action_dsl),
        ]
    )


def _plan_mentions_action(approved_plan: str, action: str) -> bool:
    return re.search(rf"`?\b{re.escape(action)}\b`?", approved_plan, flags=re.I) is not None


def _plan_approves_action(approved_plan: str, action: str) -> bool:
    negative_markers = (
        "do not",
        "don't",
        "must not",
        "should not",
        "without",
        "remove",
        "skip",
        "\u4e0d\u8981",
        "\u65e0\u9700",
        "\u4e0d\u9700\u8981",
        "\u79fb\u9664",
        "\u7981\u6b62",
    )
    negative_suffix_markers = ("not required", "should be removed", "must be removed", "\u4e0d\u9700\u8981", "\u65e0\u9700")
    action_pattern = re.compile(rf"`?\b{re.escape(action)}\b`?", flags=re.I)
    for line in approved_plan.splitlines():
        match = action_pattern.search(line)
        if not match:
            continue
        lowered = line.lower()
        if any(marker in lowered[: match.start()] for marker in negative_markers):
            continue
        if any(marker in lowered[match.end() :] for marker in negative_suffix_markers):
            continue
        return True
    return False


def _plan_mentions_rich_text_body(approved_plan: str) -> bool:
    text = approved_plan.lower()
    return any(
        marker in text
        for marker in (
            "fill_rich_text",
            "富文本",
            "正文编辑",
            "邮件正文",
            "contenteditable",
            "iframe editor",
            "rich text",
            "email body",
        )
    )


def _is_credential_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    return _is_username_fill(step) or _is_password_fill(step)


def _is_username_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    if step.value_env and step.value_env.upper() == "TEST_USERNAME":
        return True
    label = step.label.lower()
    return any(
        marker in label
        for marker in (
            "username",
            "account",
            "email",
            "mail",
            "phone",
            "mobile",
            "邮箱账号",
            "手机号码",
            "手机号",
            "账号",
            "账户",
        )
    )


def _is_password_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    if step.value_env and step.value_env.upper() == "TEST_PASSWORD":
        return True
    label = step.label.lower()
    return any(marker in label for marker in ("password", "passwd", "pwd", "输入密码", "密码"))


def _is_captcha_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    label = step.label.lower()
    if _is_sms_code_fill(step) or _is_otp_fill(step) or _is_mfa_code_fill(step):
        return False
    return any(
        marker in label
        for marker in (
            "captcha",
            "verification",
            "verify",
            "code",
            "验证码",
            "校验码",
        )
    )


def _is_sms_code_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    if step.value_env and step.value_env.upper() == "TEST_SMS_CODE":
        return True
    label = step.label.lower()
    return any(marker in label for marker in ("sms", "短信", "手机验证码", "手机校验码", "动态码"))


def _is_otp_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    if step.value_env and step.value_env.upper() == "TEST_OTP":
        return True
    label = step.label.lower()
    return any(marker in label for marker in ("otp", "one-time", "动态口令", "一次性口令"))


def _is_mfa_code_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    if step.value_env and step.value_env.upper() == "TEST_MFA_CODE":
        return True
    label = step.label.lower()
    return any(marker in label for marker in ("mfa", "2fa", "二次验证", "多因子", "安全码"))


def _plan_mentions_phone_sms_login(approved_plan: str) -> bool:
    text = approved_plan.lower()
    if re.search(r"(mobile|phone|sms).{0,40}(login|sign in|code|verification)", text):
        return True
    phone_markers = (
        "\u624b\u673a\u53f7\u767b\u5f55",
        "\u624b\u673a\u767b\u5f55",
        "\u624b\u673a\u53f7",
        "\u624b\u673a",
    )
    code_markers = (
        "\u77ed\u4fe1\u9a8c\u8bc1\u7801",
        "\u9a8c\u8bc1\u7801",
        "\u52a8\u6001\u7801",
        "\u6821\u9a8c\u7801",
        "\u53d1\u9001\u9a8c\u8bc1\u7801",
    )
    return any(marker in approved_plan for marker in phone_markers) and any(
        marker in approved_plan for marker in code_markers
    )


def _plan_requests_password_login(approved_plan: str) -> bool:
    text = approved_plan.lower()
    if re.search(r"(account|username|password).{0,24}(login|sign in)", text):
        return True
    markers = (
        "\u8d26\u53f7\u5bc6\u7801\u767b\u5f55",
        "\u5e10\u53f7\u5bc6\u7801\u767b\u5f55",
        "\u7528\u6237\u540d\u767b\u5f55",
        "\u8d26\u53f7\u767b\u5f55",
        "\u5bc6\u7801\u767b\u5f55",
        "\u7528\u6237\u540d\u548c\u5bc6\u7801",
        "\u8d26\u53f7\u548c\u5bc6\u7801",
    )
    return any(marker in approved_plan for marker in markers)


def _plan_disallows_password_login(approved_plan: str) -> bool:
    text = approved_plan.lower()
    if re.search(r"(do not|don't|without|must not|should not).{0,60}(password|username|account|test_username|test_password)", text):
        return True
    negative_patterns = (
        r"\u4e0d.{0,20}(?:\u4f7f\u7528|\u91c7\u7528|\u5305\u542b|\u4f9d\u8d56).{0,40}(?:\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u7528\u6237\u540d|\u5bc6\u7801|password|TEST_USERNAME|TEST_PASSWORD)",
        r"(?:\u65e0\u9700|\u4e0d\u9700\u8981).{0,40}(?:\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u7528\u6237\u540d|\u5bc6\u7801|password|TEST_USERNAME|TEST_PASSWORD)",
    )
    return any(re.search(pattern, approved_plan, flags=re.I) for pattern in negative_patterns)


AUTH_USERNAME_PASSWORD = "username_password"
AUTH_PHONE_SMS = "phone_sms"


def _forced_auth_strategy(text: str) -> str:
    normalized = text.lower()
    password_markers = (
        "platform_auth_strategy=password_login",
        "platform_auth_strategy=username_password",
        "test_auth_strategy=password_login",
        "test_auth_strategy=username_password",
    )
    phone_markers = (
        "platform_auth_strategy=phone_sms",
        "test_auth_strategy=phone_sms",
    )
    if any(marker in normalized for marker in password_markers):
        return AUTH_USERNAME_PASSWORD
    if any(marker in normalized for marker in phone_markers):
        return AUTH_PHONE_SMS
    return ""

def _runtime_auth_is_conditional(text: str) -> bool:
    return "platform_auth_required=conditional" in text.lower()


def _generator_contract_text(task: TestTask, approved_plan: str) -> str:
    return "\n\n".join(part for part in (task.instruction.strip(), approved_plan.strip()) if part)


def _contract_auth_strategies(contract_text: str) -> set[str]:
    planner_requires_login = _plan_approves_action(contract_text, "login_with_fields")
    if _runtime_auth_is_conditional(contract_text) and not planner_requires_login:
        return set()
    forced = (
        _forced_auth_strategy(contract_text)
        if not _runtime_auth_is_conditional(contract_text) or planner_requires_login
        else ""
    )
    if forced:
        return {forced}
    strategies: set[str] = set()
    phone_sms_login = _plan_mentions_phone_sms_login(contract_text)
    if phone_sms_login:
        strategies.add(AUTH_PHONE_SMS)
    if _plan_requests_password_login(contract_text) and not (
        phone_sms_login and _plan_disallows_password_login(contract_text)
    ):
        strategies.add(AUTH_USERNAME_PASSWORD)
    return strategies


def _action_plan_auth_strategies(action_plan: ActionPlan) -> set[str]:
    strategies: set[str] = set()
    saw_phone_field = False
    saw_security_code_field = False
    for step in action_plan.steps:
        if isinstance(step, LoginWithFields):
            fields_set = set(getattr(step, "model_fields_set", set()))
            has_security_code = bool(
                step.sms_code
                or step.sms_code_env
                or step.otp
                or step.otp_env
                or step.mfa_code
                or step.mfa_code_env
            )
            password_supplied = (
                "password" in fields_set
                or "password_env" in fields_set
                or bool(step.password)
                or step.password_env != "TEST_PASSWORD"
            )
            if has_security_code and not password_supplied:
                strategies.add(AUTH_PHONE_SMS)
            else:
                strategies.add(AUTH_USERNAME_PASSWORD)
            continue

        if isinstance(step, FillField):
            label = step.label.lower()
            if any(marker in label for marker in ("password", "passwd", "pwd", "\u5bc6\u7801", "\u53e3\u4ee4")):
                strategies.add(AUTH_USERNAME_PASSWORD)
            if any(
                marker in label
                for marker in (
                    "username",
                    "account",
                    "\u7528\u6237\u540d",
                    "\u7528\u6237",
                    "\u8d26\u53f7",
                    "\u8d26\u6237",
                )
            ):
                strategies.add(AUTH_USERNAME_PASSWORD)
            if any(marker in label for marker in ("phone", "mobile", "\u624b\u673a\u53f7", "\u624b\u673a")):
                saw_phone_field = True
            if any(
                marker in label
                for marker in (
                    "sms",
                    "code",
                    "\u77ed\u4fe1",
                    "\u9a8c\u8bc1\u7801",
                    "\u6821\u9a8c\u7801",
                    "\u52a8\u6001\u7801",
                )
            ):
                saw_security_code_field = True
            continue

        if isinstance(step, ClickText):
            text = step.text.lower()
            if any(
                marker in text
                for marker in (
                    "password login",
                    "username login",
                    "account login",
                    "\u8d26\u53f7\u5bc6\u7801\u767b\u5f55",
                    "\u7528\u6237\u540d\u767b\u5f55",
                    "\u8d26\u53f7\u767b\u5f55",
                    "\u5bc6\u7801\u767b\u5f55",
                )
            ):
                strategies.add(AUTH_USERNAME_PASSWORD)
            if any(
                marker in text
                for marker in (
                    "phone login",
                    "mobile login",
                    "sms login",
                    "\u624b\u673a\u53f7\u767b\u5f55",
                    "\u624b\u673a\u767b\u5f55",
                    "\u77ed\u4fe1\u767b\u5f55",
                    "\u9a8c\u8bc1\u7801\u767b\u5f55",
                )
            ):
                strategies.add(AUTH_PHONE_SMS)

    if saw_phone_field and saw_security_code_field:
        strategies.add(AUTH_PHONE_SMS)
    return strategies


def _setup_action_dsl_auth_conflict(contract_text: str, setup_action_dsl: str) -> str:
    if not setup_action_dsl.strip():
        return ""
    requested = _contract_auth_strategies(contract_text)
    if not requested:
        return ""
    try:
        setup_plan = parse_action_plan_json(setup_action_dsl)
    except ValueError:
        return ""
    available = _action_plan_auth_strategies(setup_plan)
    if not available:
        return ""
    if AUTH_PHONE_SMS in requested and AUTH_USERNAME_PASSWORD not in requested:
        if AUTH_USERNAME_PASSWORD in available and AUTH_PHONE_SMS not in available:
            return "setup uses username/password login while the current contract requires phone/SMS login"
    if AUTH_USERNAME_PASSWORD in requested and AUTH_PHONE_SMS not in requested:
        if AUTH_PHONE_SMS in available and AUTH_USERNAME_PASSWORD not in available:
            return "setup uses phone/SMS login while the current contract requires username/password login"
    return ""


def _compatible_setup_action_dsl(setup_action_dsl: str, contract_text: str) -> tuple[str, str | None]:
    conflict = _setup_action_dsl_auth_conflict(contract_text, setup_action_dsl)
    if not conflict:
        return setup_action_dsl, None
    return "", f"Skipped incompatible setup Action DSL: {conflict}."


def _normalize_phone_sms_login_values(values: dict[str, str | None], plan_code: str | None) -> dict[str, str | None]:
    normalized = dict(values)
    has_sms = bool(normalized.get("sms_code") or normalized.get("sms_code_env"))
    if not has_sms:
        if normalized.get("captcha"):
            normalized["sms_code"] = normalized["captcha"]
            normalized["captcha"] = None
        elif normalized.get("captcha_env"):
            normalized["sms_code_env"] = normalized["captcha_env"]
            normalized["captcha_env"] = None
        elif plan_code:
            normalized["sms_code"] = plan_code
    return normalized


def _with_phone_sms_login_strategy(
    step: LoginWithFields,
    *,
    phone_sms_login: bool,
    password_login: bool,
) -> LoginWithFields:
    if not phone_sms_login:
        return step
    update: dict[str, str | None] = {}
    if not (step.sms_code or step.sms_code_env):
        if step.captcha:
            update["sms_code"] = step.captcha
            update["captcha"] = None
        elif step.captcha_env:
            update["sms_code_env"] = step.captcha_env
            update["captcha_env"] = None
    else:
        if step.captcha:
            update["captcha"] = None
        if step.captcha_env:
            update["captcha_env"] = None
    if not password_login:
        if step.password:
            update["password"] = None
        if step.password_env != "TEST_PASSWORD":
            update["password_env"] = "TEST_PASSWORD"
    if not update:
        return step
    return step.model_copy(update=update)


def _with_password_login_strategy(step: LoginWithFields) -> LoginWithFields:
    update: dict[str, str | None] = {}
    if step.username_env != "TEST_USERNAME":
        update["username_env"] = "TEST_USERNAME"
    if step.username and re.fullmatch(r"1[3-9]\d{9}", step.username.strip()):
        update["username"] = None
    if step.password_env != "TEST_PASSWORD":
        update["password_env"] = "TEST_PASSWORD"
    for field_name in (
        "sms_code",
        "sms_code_env",
        "otp",
        "otp_env",
        "mfa_code",
        "mfa_code_env",
    ):
        if getattr(step, field_name):
            update[field_name] = None
    if not update:
        return step
    return step.model_copy(update=update)


def _first_step_value(steps: list[object], predicate: object) -> str | None:
    for step in steps:
        if callable(predicate) and predicate(step) and isinstance(step, FillField) and step.value:
            return step.value
    return None


def _first_step_value_env(steps: list[object], predicate: object) -> str | None:
    for step in steps:
        if not callable(predicate) or not predicate(step) or not isinstance(step, FillField):
            continue
        if step.value_env:
            return step.value_env
        env_name = env_name_from_placeholder(step.value)
        if env_name:
            return env_name
    return None


def _captcha_from_steps(steps: list[object]) -> str | None:
    for step in steps:
        if _is_captcha_fill(step) and step.value:
            return step.value
    return None


def _captcha_env_from_steps(steps: list[object]) -> str | None:
    for step in steps:
        if isinstance(step, LoginWithFields):
            if step.captcha_env:
                return step.captcha_env
            env_name = env_name_from_placeholder(step.captcha)
            if env_name:
                return env_name
        if isinstance(step, FillField) and _is_captcha_fill(step):
            if step.value_env:
                return step.value_env
            env_name = env_name_from_placeholder(step.value)
            if env_name:
                return env_name
    return None


def _login_values_from_steps(steps: list[object]) -> dict[str, str | None]:
    return {
        "username": _first_step_value(steps, _is_username_fill),
        "password": _first_step_value(steps, _is_password_fill),
        "captcha": _first_step_value(steps, _is_captcha_fill),
        "captcha_env": _first_step_value_env(steps, _is_captcha_fill),
        "sms_code": _first_step_value(steps, _is_sms_code_fill),
        "sms_code_env": _first_step_value_env(steps, _is_sms_code_fill),
        "otp": _first_step_value(steps, _is_otp_fill),
        "otp_env": _first_step_value_env(steps, _is_otp_fill),
        "mfa_code": _first_step_value(steps, _is_mfa_code_fill),
        "mfa_code_env": _first_step_value_env(steps, _is_mfa_code_fill),
    }


def _captcha_from_plan(approved_plan: str) -> str | None:
    for line in approved_plan.splitlines():
        if not re.search(r"captcha|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801", line, flags=re.I):
            continue
        quoted_value = re.search(r"[`\"'\u201c\u201d]([A-Za-z0-9]{1,12})[`\"'\u201c\u201d]", line)
        if quoted_value and re.search(
            r"fixed|provided|value|\u586b\u5199|\u8f93\u5165|\u56fa\u5b9a|\u63d0\u4f9b|\u660e\u786e|\u503c",
            line,
            flags=re.I,
        ):
            return quoted_value.group(1)
        patterns = (
            r"(?:captcha|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801)\s*(?:is|=|:|\uff1a|\u662f|\u4e3a|\u503c)?\s*[`\"'\u201c\u201d]?([A-Za-z0-9]{1,12})[`\"'\u201c\u201d]?",
            r"(?:\u586b\u5199|\u8f93\u5165|\u56fa\u5b9a\u8f93\u5165|\u4f7f\u7528).{0,16}(?:captcha|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801).{0,12}[`\"'\u201c\u201d]([A-Za-z0-9]{1,12})[`\"'\u201c\u201d]",
        )
        for pattern in patterns:
            match = re.search(pattern, line, flags=re.I)
            if match:
                return match.group(1)
    return None


def _phone_from_plan(approved_plan: str) -> str | None:
    phone_line_pattern = re.compile(
        r"(?:phone|mobile|\u624b\u673a\u53f7|\u624b\u673a|\u624b\u673a\u53f7\u7801)[^\n]{0,40}?(1[3-9]\d{9})",
        flags=re.I,
    )
    for line in approved_plan.splitlines():
        match = phone_line_pattern.search(line)
        if match:
            return match.group(1)
    match = re.search(r"(?<!\d)(1[3-9]\d{9})(?!\d)", approved_plan)
    return match.group(1) if match else None


def _is_login_click(step: object) -> bool:
    if not isinstance(step, ClickText):
        return False
    normalized = re.sub(r"\s+", "", step.text).lower()
    return normalized in {"login", "signin", "登录", "登陆"}


def _is_rich_text_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    label = step.label.lower()
    if any(marker in label for marker in ("主题", "收件人", "subject", "recipient", "to:")):
        return False
    return any(
        marker in label
        for marker in (
            "正文",
            "邮件正文",
            "内容",
            "编辑区",
            "body",
            "content",
            "message",
            "rich text",
            "editor",
        )
    ) or bool(step.value and ("\n" in step.value or len(step.value) >= 30))


def _is_search_fill(step: object) -> bool:
    if not isinstance(step, FillField):
        return False
    label = re.sub(r"\s+", "", step.label).lower()
    return any(
        marker in label
        for marker in ("search", "keyword", "query", "filter", "搜索", "关键词", "查询", "筛选", "检索")
    )


def _is_search_submit_click(step: object) -> bool:
    if not isinstance(step, ClickText):
        return False
    return re.sub(r"\s+", "", step.text).lower() in {
        "search",
        "query",
        "filter",
        "搜索",
        "查询",
        "筛选",
        "检索",
    }


def _plan_describes_search_field(contract_text: str, label: str) -> bool:
    return field_is_search_or_filter(contract_text, label)


def _normalize_search_actions(
    steps: list[object],
    contract_text: str = "",
) -> tuple[list[object], bool]:
    normalized: list[object] = []
    index = 0
    changed = False
    while index < len(steps):
        step = steps[index]
        following = steps[index + 1] if index + 1 < len(steps) else None
        after_following = steps[index + 2] if index + 2 < len(steps) else None
        if (
            isinstance(step, FillField)
            and (_is_search_fill(step) or _plan_describes_search_field(contract_text, step.label))
            and step.value
            and _is_search_submit_click(following)
        ):
            if (
                isinstance(after_following, ClickText)
                and after_following.text.strip() == step.value.strip()
            ):
                normalized.append(
                    SearchAndSelect(
                        action="search_and_select",
                        label=step.label,
                        value=step.value,
                        result_text=after_following.text,
                        valueSource=step.value_source,
                        evidenceRef=step.evidence_ref,
                    )
                )
                index += 3
            else:
                normalized.append(
                    Search(
                        action="search",
                        label=step.label,
                        value=step.value,
                        allowEmpty=step.allow_empty,
                        valueSource=step.value_source,
                        evidenceRef=step.evidence_ref,
                        expectedResult=(step.value if step.value_source == "planner-observed" else None),
                    )
                )
                index += 2
            changed = True
            continue
        if (
            isinstance(step, Search)
            and bool(step.value)
            and _is_search_submit_click(following)
        ):
            normalized.append(step)
            changed = True
            index += 2
            continue
        if (
            isinstance(step, Search)
            and bool(step.value)
            and isinstance(following, ClickText)
            and following.text.strip() == step.value.strip()
        ):
            normalized.append(
                SearchAndSelect(
                    action="search_and_select",
                    label=step.label,
                    value=step.value,
                    result_text=following.text,
                    valueSource=step.value_source,
                    evidenceRef=step.evidence_ref,
                )
            )
            changed = True
            index += 2
            continue
        normalized.append(step)
        index += 1
    return normalized, changed


def _normalize_existing_business_value_actions(
    contract_text: str,
    steps: list[object],
) -> tuple[list[object], bool]:
    """Bind existing-value fields to Planner evidence without naming field types."""

    normalized: list[object] = []
    changed = False
    for step in steps:
        if not isinstance(step, (FillField, Search, SearchAndSelect)):
            normalized.append(step)
            continue

        if field_explicitly_allows_empty(contract_text, step.label):
            if isinstance(step, FillField):
                updated = step.model_copy(
                    update={
                        "value": "",
                        "value_env": None,
                        "allow_empty": True,
                        "value_source": None,
                        "evidence_ref": None,
                    }
                )
            elif isinstance(step, Search):
                updated = step.model_copy(
                    update={
                        "value": "",
                        "value_from_context": None,
                        "allow_empty": True,
                        "value_source": None,
                        "evidence_ref": None,
                        "expected_result": None,
                    }
                )
            elif field_is_search_or_filter(contract_text, step.label):
                updated = Search(
                    action="search",
                    label=step.label,
                    value="",
                    allowEmpty=True,
                )
            else:
                updated = FillField(
                    action="fill_field",
                    label=step.label,
                    value="",
                    allowEmpty=True,
                )
            changed = changed or updated != step
            normalized.append(updated)
            continue

        if not field_requires_existing_value(contract_text, step.label):
            normalized.append(step)
            continue

        observed = evidence_for_field(contract_text, step.label)
        if observed is None:
            normalized.append(step)
            continue

        update: dict[str, object] = {
            "value": observed.value,
            "value_source": "planner-observed",
            "evidence_ref": observed.evidence,
        }
        if isinstance(step, FillField):
            update["value_env"] = None
            if field_is_search_or_filter(contract_text, step.label):
                updated = Search(
                    action="search",
                    label=step.label,
                    value=observed.value,
                    valueSource="planner-observed",
                    evidenceRef=observed.evidence,
                    expectedResult=observed.value,
                )
                changed = changed or updated != step
                normalized.append(updated)
                continue
        elif isinstance(step, Search):
            update["value_from_context"] = None
            update["expected_result"] = observed.value
        else:
            update["result_text"] = observed.value
        updated = step.model_copy(update=update)
        changed = changed or updated != step
        normalized.append(updated)
    return normalized, changed


def _literal_in_contract(
    value: str,
    contract_text: str,
    setup_action_dsl: str = "",
) -> bool:
    text = str(value or "").strip()
    if not text:
        return False

    haystack = f"{contract_text}\n{setup_action_dsl}".lower()
    variants = {
        text.lower(),
        text.replace("\\/", "/").lower(),
        text.replace("/", "\\/").lower(),
    }

    return any(variant in haystack for variant in variants)


def _looks_like_generated_url_guess(text: str) -> bool:
    value = str(text or "").strip()

    if not value:
        return True

    generic_guesses = {
        "/portal",
        "portal",
        "/dashboard",
        "dashboard",
        "/home",
        "home",
        "/workbench",
        "workbench",
    }

    if value.lower() in generic_guesses:
        return True

    return bool(
        re.fullmatch(
            r"/[a-z][a-z0-9_-]*(?:/[a-z0-9_-]+){0,3}",
            value,
            flags=re.I,
        )
    )


def _looks_like_generated_page_text_guess(text: str) -> bool:
    value = str(text or "").strip()
    lower = value.lower()

    return bool(
        "dashboard tiles" in lower
        or "navigation menu" in lower
        or "main workspace" in lower
        or "主工作区" in value
        or "导航菜单" in value
        or "主页面" in value
    )


def _normalize_unobserved_route_assertions(
    approved_plan: str,
    steps: list[object],
    *,
    setup_action_dsl: str = "",
) -> tuple[list[object], bool, list[str]]:
    normalized_steps: list[object] = []
    changed = False
    removed: list[str] = []

    for step in steps:
        if isinstance(step, ExpectUrlContains):
            expected_url = str(step.text or "").strip()

            if _literal_in_contract(
                expected_url,
                approved_plan,
                setup_action_dsl,
            ):
                normalized_steps.append(step)
                continue

            if _looks_like_generated_url_guess(expected_url):
                changed = True
                removed.append(
                    f"expect_url_contains({expected_url!r})"
                )
                continue

            changed = True
            removed.append(
                f"expect_url_contains({expected_url!r})"
            )
            continue

        if isinstance(step, ExpectPageOrPanelContains):
            texts = [
                str(text).strip()
                for text in step.texts
                if str(text or "").strip()
            ]

            observed_texts = [
                text
                for text in texts
                if _literal_in_contract(
                    text,
                    approved_plan,
                    setup_action_dsl,
                )
            ]

            if observed_texts:
                if len(observed_texts) != len(texts):
                    changed = True
                    removed.append(
                        "partial expect_page_or_panel_contains unobserved texts"
                    )
                    normalized_steps.append(
                        step.model_copy(
                            update={"texts": observed_texts}
                        )
                    )
                else:
                    normalized_steps.append(step)
                continue

            if texts and any(
                _looks_like_generated_page_text_guess(text)
                for text in texts
            ):
                changed = True
                removed.append(
                    f"expect_page_or_panel_contains({texts!r})"
                )
                continue

            normalized_steps.append(step)
            continue

        normalized_steps.append(step)

    return normalized_steps, changed, removed


def _is_single_save_success_assertion(step: object, approved_plan: str) -> bool:
    if not isinstance(step, ExpectTextVisible):
        return False
    text = step.text.strip()
    if text not in {"保存成功", "已保存", "存草稿成功"}:
        return False
    return any(marker in approved_plan for marker in ("保存成功", "已保存", "存草稿成功", "保存草稿成功"))


def _with_login_captcha(step: LoginWithFields, captcha: str | None) -> LoginWithFields:
    if not captcha or step.captcha:
        return step
    return step.model_copy(update={"captcha": captcha})


def _with_login_captcha_env(step: LoginWithFields, captcha_env: str | None) -> LoginWithFields:
    if not captcha_env:
        return step
    return step.model_copy(update={"captcha": None, "captcha_env": captcha_env})


def _normalize_login_captcha_env(step: LoginWithFields) -> LoginWithFields:
    env_name = step.captcha_env or env_name_from_placeholder(step.captcha)
    if not env_name:
        return step
    return step.model_copy(update={"captcha": None, "captcha_env": env_name})


def _with_login_values(step: LoginWithFields, values: dict[str, str | None]) -> LoginWithFields:
    update: dict[str, str | None] = {}
    for key in (
        "username",
        "password",
        "sms_code",
        "sms_code_env",
        "otp",
        "otp_env",
        "mfa_code",
        "mfa_code_env",
    ):
        if values.get(key) and not getattr(step, key):
            update[key] = values[key]
    if not update:
        return step
    return step.model_copy(update=update)


def _with_phone_login_username(step: LoginWithFields, phone: str | None) -> LoginWithFields:
    if not phone or (step.username == phone and step.username_env == "TEST_PHONE"):
        return step
    return step.model_copy(update={"username": phone, "username_env": "TEST_PHONE"})


def _plan_mentions_modal_close(approved_plan: str) -> bool:
    text = approved_plan.lower()
    if _plan_mentions_action(approved_plan, "close_modal") or _plan_mentions_action(approved_plan, "expect_modal_closed"):
        return True
    return bool(
        re.search(r"(close|closed|dismiss).{0,24}(modal|dialog|drawer|window)", text)
        or re.search(r"\u5173\u95ed.{0,24}(\u7a97\u53e3|\u5f39\u7a97|\u5bf9\u8bdd\u6846|\u62bd\u5c49)", approved_plan)
        or re.search(r"(\u7a97\u53e3|\u5f39\u7a97|\u5bf9\u8bdd\u6846|\u62bd\u5c49).{0,24}\u5173\u95ed", approved_plan)
        or "\u6b63\u786e\u5173\u95ed" in approved_plan
    )


def _is_modal_close_click(step: object) -> bool:
    if not isinstance(step, ClickText):
        return False
    normalized = re.sub(r"\s+", "", step.text).lower()
    return normalized in {
        "close",
        "closed",
        "dismiss",
        "cancel",
        "x",
        "\u00d7",
        "\u5173\u95ed",
        "\u5173\u95ed\u7a97\u53e3",
        "\u5173\u95ed\u5f39\u7a97",
        "\u53d6\u6d88",
    }


def _modal_title_from_plan(approved_plan: str) -> str | None:
    quoted_title_patterns = (
        r"(?:modal|dialog|drawer|window)\s*(?:title|name)?[^\n\"'\u201c\u201d]{0,16}[\"'\u201c\u201d]([^\"'\u201c\u201d]{1,24})[\"'\u201c\u201d]",
        r"(?:窗口|弹窗|对话框|抽屉)[^\n\"'\u201c\u201d]{0,16}[\"'\u201c\u201d]([^\"'\u201c\u201d]{1,24})[\"'\u201c\u201d]",
        r"[\"'\u201c\u201d]([^\"'\u201c\u201d]{1,24})[\"'\u201c\u201d][^\n\"'\u201c\u201d]{0,8}(?:窗口|弹窗|对话框|抽屉)",
    )
    for pattern in quoted_title_patterns:
        for match in re.finditer(pattern, approved_plan, flags=re.I):
            title = match.group(1).strip()
            if title:
                return title
    if "\u67e5\u770b" in approved_plan:
        return "\u67e5\u770b"
    return None


def _table_serial_from_plan(approved_plan: str) -> str | None:
    patterns = (
        r"(?:\u5e8f\u53f7|\u7f16\u53f7|serial|no\.?)\s*(?:\u4e3a|=|:|\uff1a)?\s*[`\"'\u201c\u201d]?(\d{1,8})[`\"'\u201c\u201d]?",
        r"(?:\u5b9a\u4f4d|\u627e\u5230).{0,24}(?:\u5e8f\u53f7|\u7f16\u53f7).{0,12}[`\"'\u201c\u201d]?(\d{1,8})[`\"'\u201c\u201d]?",
    )
    for pattern in patterns:
        match = re.search(pattern, approved_plan, flags=re.I)
        if match:
            return match.group(1)
    return None


def _table_position_from_plan(approved_plan: str) -> int | None:
    patterns = (
        r"第\s*(\d{1,8})\s*(?:条|行|个)(?:记录|数据|订单|结果)?",
        r"(?:the\s+)?(\d{1,8})(?:st|nd|rd|th)\s+(?:visible\s+)?(?:row|record|result)",
        r"(?:position|row\s+position)\s*(?:=|:|is)?\s*(\d{1,8})",
    )
    for pattern in patterns:
        match = re.search(pattern, approved_plan, flags=re.I)
        if match:
            return int(match.group(1))
    return None


def _table_row_text_from_plan(approved_plan: str, step: ClickTableRowAction) -> str | None:
    patterns = (
        r"(?:\u884c\u6587\u672c\u5305\u542b|\u4e1a\u52a1\u6587\u672c.{0,16}(?:\u4f8b\u5982|\u4e3a|\u662f)|\u540d\u79f0\s*[：:])\s*[`\"'\u201c\u201d]([^`\"'\u201c\u201d\n]{1,80})[`\"'\u201c\u201d]",
        r"(?:row\s*text|record\s*text|name)\s*(?:contains|=|:)\s*[`\"']([^`\"'\n]{1,80})[`\"']",
    )
    ignored = {
        (step.action_text or "").strip(),
        (step.column_hint or "").strip(),
        (step.table_hint or "").strip(),
        "\u67e5\u770b",
        "\u64cd\u4f5c",
    }
    for pattern in patterns:
        for match in re.finditer(pattern, approved_plan, flags=re.I):
            candidate = match.group(1).strip()
            if not candidate or candidate in ignored:
                continue
            if re.fullmatch(r"\d{1,8}", candidate):
                continue
            return candidate
    return None


def _enrich_table_row_action_from_plan(approved_plan: str, step: ClickTableRowAction) -> ClickTableRowAction:
    if step.row_match is not None:
        return step
    updates: dict[str, object] = {}
    dynamic_object = any(
        marker in approved_plan.lower()
        for marker in (
            "本次创建",
            "刚刚创建",
            "目标订单",
            "createdordernumber",
            "created order",
            "just created",
        )
    )
    planned_serial = None if dynamic_object else _table_serial_from_plan(approved_plan)
    position = _table_position_from_plan(approved_plan)
    serial = planned_serial or (step.serial if position is None and not dynamic_object else None)
    row_text = step.row_text or _table_row_text_from_plan(approved_plan, step)
    if serial:
        updates.update(
            {
                "row_match": ColumnValueRowMatch(
                    type="column-value",
                    column="序号",
                    operator="equals",
                    value=serial,
                ),
                "serial": None,
                "row": None,
            }
        )
    elif position is not None:
        updates.update(
            {
                "row_match": PositionRowMatch(type="position", position=position),
                "row": None,
                "serial": None,
            }
        )
    if row_text and not step.row_text:
        updates["row_text"] = row_text
    if not updates:
        return step
    return step.model_copy(update=updates)


def _modal_title_is_business_row_text(title: str | None, row_texts: set[str]) -> bool:
    if not title:
        return False
    normalized_title = re.sub(r"\s+", "", title)
    return any(normalized_title == re.sub(r"\s+", "", row_text) for row_text in row_texts if row_text)


def _normalize_modal_titles_from_plan(approved_plan: str, steps: list[object]) -> tuple[list[object], bool]:
    suggested_title = _modal_title_from_plan(approved_plan)
    if not suggested_title:
        return steps, False

    row_texts = {
        step.row_text
        for step in steps
        if isinstance(step, ClickTableRowAction) and step.row_text
    }
    if not row_texts:
        return steps, False

    normalized_steps: list[object] = []
    changed = False
    for step in steps:
        if isinstance(step, (ExpectModalOpen, CloseModal, ExpectModalClosed)) and _modal_title_is_business_row_text(
            step.title,
            row_texts,
        ):
            normalized_steps.append(step.model_copy(update={"title": suggested_title}))
            changed = True
        else:
            normalized_steps.append(step)
    return normalized_steps, changed


def _align_action_plan_with_planner_contract(
    approved_plan: str,
    action_plan: ActionPlan,
    *,
    setup_action_dsl: str = "",
) -> ActionPlan:
    steps = list(action_plan.steps)
    notes = list(action_plan.notes)

    plan_captcha_env = _captcha_env_from_steps(steps)
    plan_captcha = None if plan_captcha_env else (_captcha_from_steps(steps) or _captcha_from_plan(approved_plan))
    login_values = _login_values_from_steps(steps)
    planner_requires_login = _plan_approves_action(approved_plan, "login_with_fields")
    conditional_runtime_auth = _runtime_auth_is_conditional(approved_plan)
    forced_auth_strategy = (
        _forced_auth_strategy(approved_plan)
        if not conditional_runtime_auth or planner_requires_login
        else ""
    )
    auth_inference_allowed = not conditional_runtime_auth or planner_requires_login
    if (
        forced_auth_strategy == AUTH_USERNAME_PASSWORD
        and not plan_captcha_env
        and not plan_captcha
        and re.search(r"\bTEST_CAPTCHA\b", approved_plan, flags=re.I)
    ):
        plan_captcha_env = "TEST_CAPTCHA"
    phone_sms_login = auth_inference_allowed and (
        forced_auth_strategy == AUTH_PHONE_SMS
        or (not forced_auth_strategy and _plan_mentions_phone_sms_login(approved_plan))
    )
    password_login = auth_inference_allowed and (
        forced_auth_strategy == AUTH_USERNAME_PASSWORD
        or (
            not forced_auth_strategy
            and _plan_requests_password_login(approved_plan)
            and not (phone_sms_login and _plan_disallows_password_login(approved_plan))
        )
    )
    plan_phone = _phone_from_plan(approved_plan) if phone_sms_login else None
    if phone_sms_login:
        login_values = _normalize_phone_sms_login_values(login_values, plan_captcha)
        if plan_phone:
            login_values["username"] = plan_phone
        plan_captcha = None
        plan_captcha_env = None
        if not password_login:
            login_values["password"] = None
    elif password_login:
        for key in ("sms_code", "sms_code_env", "otp", "otp_env", "mfa_code", "mfa_code_env"):
            login_values[key] = None
        if login_values.get("username") and re.fullmatch(r"1[3-9]\d{9}", str(login_values["username"]).strip()):
            login_values["username"] = None
    if plan_captcha and not login_values.get("captcha") and not login_values.get("captcha_env"):
        login_values["captcha"] = plan_captcha
    if plan_captcha_env and not login_values.get("captcha_env"):
        login_values["captcha_env"] = plan_captcha_env
    login_action_required = planner_requires_login or (
        (phone_sms_login or password_login) and not setup_action_dsl.strip()
    )
    if conditional_runtime_auth and not planner_requires_login:
        filtered_steps = [
            step
            for step in steps
            if not isinstance(step, LoginWithFields)
            and not _is_credential_fill(step)
            and not _is_login_click(step)
            and not _is_captcha_fill(step)
            and not _is_sms_code_fill(step)
            and not _is_otp_fill(step)
            and not _is_mfa_code_fill(step)
        ]
        if len(filtered_steps) != len(steps):
            notes.append(
                "Contract normalizer removed login steps because runtime credentials were conditional and the Planner did not approve login_with_fields."
            )
        steps = filtered_steps
    if login_action_required:
        has_login = any(isinstance(step, LoginWithFields) for step in steps)
        if has_login:
            normalized_login_steps: list[object] = []
            changed_login = False
            for step in steps:
                if (
                    _is_credential_fill(step)
                    or _is_login_click(step)
                    or _is_captcha_fill(step)
                    or _is_sms_code_fill(step)
                    or _is_otp_fill(step)
                    or _is_mfa_code_fill(step)
                ):
                    changed_login = True
                    continue
                if isinstance(step, LoginWithFields):
                    updated = _with_login_captcha_env(step, plan_captcha_env)
                    updated = _with_login_captcha(updated, plan_captcha)
                    updated = _with_login_values(updated, login_values)
                    updated = _normalize_login_captcha_env(updated)
                    updated = _with_phone_login_username(updated, plan_phone)
                    updated = _with_phone_sms_login_strategy(
                        updated,
                        phone_sms_login=phone_sms_login,
                        password_login=password_login,
                    )
                    if password_login and not phone_sms_login:
                        updated = _with_password_login_strategy(updated)
                    changed_login = changed_login or updated is not step
                    normalized_login_steps.append(updated)
                else:
                    normalized_login_steps.append(step)
            steps = normalized_login_steps
            if changed_login:
                notes.append("Contract normalizer merged login-only field fills, including fixed captcha when present, into login_with_fields.")
        elif setup_action_dsl.strip():
            notes.append(
                "Contract normalizer skipped login_with_fields insertion because verified setup Action DSL is already prepended."
            )
        else:
            steps = [
                step
                for step in steps
                if not _is_credential_fill(step)
                and not _is_login_click(step)
                and not _is_captcha_fill(step)
                and not _is_sms_code_fill(step)
                and not _is_otp_fill(step)
                and not _is_mfa_code_fill(step)
            ]
            steps.insert(
                0,
                LoginWithFields(
                    action="login_with_fields",
                    username=login_values.get("username"),
                    password=login_values.get("password"),
                    captcha=login_values.get("captcha"),
                    captcha_env=login_values.get("captcha_env"),
                    sms_code=login_values.get("sms_code"),
                    sms_code_env=login_values.get("sms_code_env"),
                    otp=login_values.get("otp"),
                    otp_env=login_values.get("otp_env"),
                    mfa_code=login_values.get("mfa_code"),
                    mfa_code_env=login_values.get("mfa_code_env"),
                ),
            )
            notes.append("Contract normalizer replaced credential/captcha fill/click steps with login_with_fields from the Planner outline.")

    steps, changed_existing_values = _normalize_existing_business_value_actions(
        approved_plan,
        steps,
    )
    if changed_existing_values:
        notes.append(
            "Contract normalizer bound existing business fields to Planner-observed values and preserved explicit per-field empty semantics."
        )

    steps, changed_search_actions = _normalize_search_actions(steps, approved_plan)
    if changed_search_actions:
        notes.append("Contract normalizer moved keyword flows onto shared search/search_and_select actions.")

    if _plan_mentions_rich_text_body(approved_plan):
        normalized_steps: list[object] = []
        changed = False
        for step in steps:
            if _is_rich_text_fill(step):
                normalized_steps.append(
                    FillRichText(action="fill_rich_text", label=step.label, value=step.value, value_env=step.value_env)
                )
                changed = True
            else:
                normalized_steps.append(step)
        if changed:
            steps = normalized_steps
            notes.append("Contract normalizer replaced body fill_field with fill_rich_text for a Planner-identified rich text editor.")

    normalized_steps = []
    changed_save_assertion = False
    for step in steps:
        if _is_single_save_success_assertion(step, approved_plan):
            normalized_steps.append(
                ExpectAnyTextVisible(
                    action="expect_any_text_visible",
                    texts=["保存成功", "已保存", "存草稿成功", "保存草稿成功"],
                )
            )
            changed_save_assertion = True
        else:
            normalized_steps.append(step)
    if changed_save_assertion:
        steps = normalized_steps
        notes.append("Contract normalizer replaced a single save-success assertion with expect_any_text_visible candidates.")

    table_steps: list[object] = []
    changed_table_targets = False
    for step in steps:
        if isinstance(step, ClickTableRowAction):
            updated = _enrich_table_row_action_from_plan(approved_plan, step)
            changed_table_targets = changed_table_targets or updated != step
            table_steps.append(updated)
        else:
            table_steps.append(step)
    if changed_table_targets:
        steps = table_steps
        notes.append("Contract normalizer enriched table row actions with Planner-observed stable rowText targets and non-dynamic serials only.")

    steps, changed_modal_titles = _normalize_modal_titles_from_plan(approved_plan, steps)
    if changed_modal_titles:
        notes.append("Contract normalizer replaced row business text used as modal title with the Planner-observed dialog title.")

    if _plan_mentions_modal_close(approved_plan):
        normalized_steps = []
        changed_modal_close = False
        last_modal_title = _modal_title_from_plan(approved_plan)
        for step in steps:
            if isinstance(step, ExpectModalOpen):
                last_modal_title = step.title or last_modal_title
                normalized_steps.append(step)
                continue
            if _is_modal_close_click(step):
                normalized_steps.append(CloseModal(action="close_modal", title=last_modal_title))
                changed_modal_close = True
                continue
            normalized_steps.append(step)

        steps_with_close_assertion = []
        for index, step in enumerate(normalized_steps):
            steps_with_close_assertion.append(step)
            if isinstance(step, CloseModal):
                following = normalized_steps[index + 1] if index + 1 < len(normalized_steps) else None
                if not isinstance(following, ExpectModalClosed):
                    steps_with_close_assertion.append(ExpectModalClosed(action="expect_modal_closed", title=step.title))
                    changed_modal_close = True
        if changed_modal_close:
            steps = steps_with_close_assertion
            notes.append("Contract normalizer replaced modal close text clicks with close_modal plus expect_modal_closed.")

    detail_plan, changed_detail_contract = normalize_detail_presentation_actions(
        ActionPlan(steps=steps, notes=notes),
        plan_text=approved_plan,
    )
    steps = list(detail_plan.steps)
    notes = list(detail_plan.notes)

    steps, changed_unobserved_assertions, removed_assertions = (
        _normalize_unobserved_route_assertions(
            approved_plan,
            steps,
            setup_action_dsl=setup_action_dsl,
        )
    )

    if changed_unobserved_assertions:
        notes.append(
            "Contract normalizer removed unobserved route assertions: "
            + "; ".join(removed_assertions[:6])
        )

    runtime_capture_plan, changed_runtime_capture = ensure_runtime_capture_contract(
        approved_plan,
        approved_plan,
        ActionPlan(steps=steps, notes=notes),
    )
    if changed_runtime_capture:
        steps = list(runtime_capture_plan.steps)
        notes = list(runtime_capture_plan.notes)

    return ActionPlan(steps=steps, notes=notes)


def _runner_failure_context(result: RunnerResult) -> str:
    return compact_runner_failure(result, max_tokens=10_000)


def _build_live_repair_message(
    task: TestTask,
    approved_plan: str,
    action_dsl: str,
    runner_result: RunnerResult,
    *,
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> str:
    return "\n".join(
        [
            _build_generator_message(
                task,
                approved_plan,
                setup_context=setup_context,
                generation_context=generation_context,
                recovery_dossier=recovery_dossier,
            ),
            "",
            "Generator live verification executed the rendered Playwright Test and it failed.",
            "Repair the Action DSL only. Do not return TypeScript.",
            "If a verified setup/route context is provided, repair only the case-specific terminal DSL; the system will prepend the setup again.",
            "Prefer changing the DSL to use safer generic actions or fewer brittle pre-action assertions.",
            "If a login helper failed because the login form is inside a frame or dynamic container, keep the login_with_fields action; the renderer/helper layer owns frame-safe login behavior.",
            "",
            "Previous Action DSL:",
            f"```json\n{compact_previous_output(action_dsl, max_tokens=6_000)}\n```",
            "",
            "Runner live verification failure context:",
            _runner_failure_context(runner_result),
        ]
    )


def _validate_rendered_code(code: str, *, business_context: str = "") -> str | None:
    validation_error = validate_generated_code_for_runner(
        code,
        check_runtime_env=False,
        business_context=business_context,
    )
    if validation_error:
        return validation_error
    return validate_generated_code_syntax_for_runner(code, business_context=business_context)


def _capability_advisory_notes(approved_plan: str) -> list[str]:
    analysis = analyze_plan_capabilities(approved_plan)
    blockers = [*analysis["unsupported"], *analysis["environment_blockers"]]
    if not blockers:
        return []
    notes = [
        "Capability Registry advisory only: Generator no longer blocks code generation for unsupported or environment-blocked capability mentions.",
        f"Advisory capabilities: {', '.join(blockers)}.",
    ]
    recommendations = analysis["recommendations"]
    if recommendations:
        notes.extend(recommendations)
    return notes


def compose_action_plan_with_setup(
    setup_action_dsl: str,
    case_action_plan: ActionPlan,
    *,
    contract_text: str = "",
) -> ActionPlan:
    """Prepend a verified setup Action DSL to a case-specific ActionPlan."""

    if not setup_action_dsl.strip():
        return case_action_plan
    conflict = _setup_action_dsl_auth_conflict(contract_text, setup_action_dsl) if contract_text else ""
    if conflict:
        return ActionPlan(
            steps=[*case_action_plan.steps],
            notes=[*case_action_plan.notes, f"Skipped incompatible setup Action DSL: {conflict}."],
        )
    setup_plan = parse_action_plan_json(setup_action_dsl)
    case_steps = list(case_action_plan.steps)
    if any(isinstance(step, LoginWithFields) for step in setup_plan.steps):
        # The setup is a deterministic executable prerequisite.  A Planner
        # recovery may restate authentication in its outline even though the
        # same setup is prepended again by Generator.  Remove only a repeated
        # *leading precondition prefix* through the first duplicate login;
        # never remove a later login that follows a real case action and may
        # intentionally test re-authentication/session expiry.
        first_business_action = next(
            (
                index
                for index, step in enumerate(case_steps)
                if str(getattr(step, "action", "") or "")
                not in {
                    "expect_url_contains",
                    "expect_text_visible",
                    "expect_any_text_visible",
                    "expect_page_or_panel_contains",
                    "expect_page_interactive",
                    "take_evidence_screenshot",
                    "login_with_fields",
                }
            ),
            len(case_steps),
        )
        duplicate_login_index = next(
            (
                index
                for index, step in enumerate(case_steps[:first_business_action])
                if isinstance(step, LoginWithFields)
            ),
            -1,
        )
        if duplicate_login_index >= 0:
            case_steps = case_steps[duplicate_login_index + 1 :]
    return ActionPlan(
        steps=[*setup_plan.steps, *case_steps],
        notes=[
            *setup_plan.notes,
            *case_action_plan.notes,
            *(
                ["Removed a repeated leading authentication prefix because verified setup already performs login."]
                if len(case_steps) != len(case_action_plan.steps)
                else []
            ),
            "Composed verified setup route Action DSL before the case-specific actions.",
        ],
    )


async def generate_playwright_test(
    *,
    task: TestTask,
    approved_plan: str,
    provider_id: str,
    model_name: str,
    verify_with_runner: bool = False,
    case_id: str = "",
    browser_headless: bool | None = None,
    setup_action_dsl: str = "",
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: RecoveryDossier | dict[str, object] | None = None,
) -> GeneratedTestResult:
    from .graph import _create_model, _message_text

    if not approved_plan.strip():
        return GeneratedTestResult(
            success=False,
            error="Generator requires an approved test plan.",
            steps=["Generator skipped because the approved plan is empty."],
        )

    contract_text = _generator_contract_text(task, approved_plan)
    setup_action_dsl, setup_compatibility_note = _compatible_setup_action_dsl(setup_action_dsl, contract_text)
    if setup_compatibility_note:
        setup_context = ""

    capability_advisories = _capability_advisory_notes(approved_plan)

    model = _create_model(provider_id, model_name)
    generator_context = _build_generator_context_result(
        task,
        approved_plan,
        setup_context=setup_context,
        generation_context=generation_context,
        recovery_dossier=recovery_dossier,
    )
    response = await model.ainvoke(
        [
            SystemMessage(content=GENERATOR_SYSTEM_PROMPT),
            HumanMessage(content=generator_context.rendered),
        ]
    )
    model_output = _message_text(response).strip()
    raw_output = redact_sensitive_text(model_output)
    steps = [
        "Generator requested a structured Action DSL from the approved plan.",
        context_budget_step("Generator prompt", generator_context),
    ]
    if capability_advisories:
        steps.append("Generator treated Capability Registry findings as advisory and continued generation.")
    if setup_compatibility_note:
        steps.append(setup_compatibility_note)

    normalized_model_output, removed_explorer_actions = _normalize_explorer_only_model_actions(
        model_output,
        initial_url=task.initial_url,
    )
    if removed_explorer_actions:
        steps.append(
            "Generator normalized redundant Planner-only actions before DSL validation: "
            + ", ".join(removed_explorer_actions)
            + "."
        )
    try:
        action_plan = parse_action_plan_json(normalized_model_output)
    except ValueError as first_error:
        steps.append("Generator DSL failed schema validation; requesting one repair attempt.")
        repair_response = await model.ainvoke(
            [
                SystemMessage(content=GENERATOR_SYSTEM_PROMPT),
                HumanMessage(
                    content=_build_repair_message(
                        task,
                        approved_plan,
                        raw_output,
                        str(first_error),
                        setup_context=setup_context,
                        generation_context=generation_context,
                        recovery_dossier=recovery_dossier,
                    )
                ),
            ]
        )
        repair_model_output = _message_text(repair_response).strip()
        repair_output = redact_sensitive_text(repair_model_output)
        normalized_repair_output, removed_repair_actions = _normalize_explorer_only_model_actions(
            repair_model_output,
            initial_url=task.initial_url,
        )
        if removed_repair_actions:
            steps.append(
                "Generator normalized redundant Planner-only actions in the DSL repair: "
                + ", ".join(removed_repair_actions)
                + "."
            )
        try:
            action_plan = parse_action_plan_json(normalized_repair_output)
        except ValueError as second_error:
            return GeneratedTestResult(
                success=False,
                summary="Generator could not produce schema-valid Action DSL.",
                raw_output=f"{raw_output}\n\n--- DSL repair attempt ---\n\n{repair_output}",
                steps=steps,
                error=f"Action DSL validation failed: {second_error}",
            )
        raw_output = f"{raw_output}\n\n--- DSL repair attempt ---\n\n{repair_output}"
        steps.append("Generator repair attempt produced schema-valid Action DSL.")

    action_plan = _align_action_plan_with_planner_contract(
        contract_text,
        action_plan,
        setup_action_dsl=setup_action_dsl,
    )
    action_plan = _enforce_instruction_scope(
        task,
        action_plan,
        setup_action_dsl=setup_action_dsl,
    )
    case_dsl_json = action_plan_to_json(action_plan)
    try:
        action_plan = compose_action_plan_with_setup(setup_action_dsl, action_plan, contract_text=contract_text)
    except ValueError as exc:
        return GeneratedTestResult(
            success=False,
            summary="Generator could not compose the shared setup route Action DSL.",
            raw_output=raw_output,
            steps=steps,
            error=f"Setup Action DSL validation failed: {exc}",
        )
    action_plan = normalize_runtime_action_plan(action_plan)
    contract_notes = [note for note in action_plan.notes if note.startswith("Contract normalizer")]
    steps.extend(contract_notes)
    if setup_action_dsl.strip():
        steps.append("Generator prepended the verified shared setup route Action DSL before rendering code.")
    dsl_json = action_plan_to_json(action_plan)
    metadata = action_plan_metadata(action_plan)
    code = render_playwright_test(task, action_plan, planner_context=approved_plan)
    risk_findings = analyze_generator_risks(
        action_plan,
        code,
        approved_plan,
        requirement_text=task.instruction,
    )
    risk_error = format_blocking_risk_error(risk_findings)
    if risk_error:
        steps.append("Generator G001-G013 checks rejected the first rendered candidate; requesting one DSL-level repair.")
        risk_repair_response = await model.ainvoke(
            [
                SystemMessage(content=GENERATOR_SYSTEM_PROMPT),
                HumanMessage(
                    content=_build_risk_repair_message(
                        task,
                        approved_plan,
                        case_dsl_json,
                        risk_error,
                        setup_context=setup_context,
                        generation_context=generation_context,
                        recovery_dossier=recovery_dossier,
                    )
                ),
            ]
        )
        risk_repair_model_output = _message_text(risk_repair_response).strip()
        risk_repair_output = redact_sensitive_text(risk_repair_model_output)
        raw_output = f"{raw_output}\n\n--- G001-G013 DSL repair attempt ---\n\n{risk_repair_output}"
        try:
            repaired_case_plan = parse_action_plan_json(risk_repair_model_output)
            repaired_case_plan = _align_action_plan_with_planner_contract(
                contract_text,
                repaired_case_plan,
                setup_action_dsl=setup_action_dsl,
            )
            repaired_case_plan = _enforce_instruction_scope(
                task,
                repaired_case_plan,
                setup_action_dsl=setup_action_dsl,
            )
            case_dsl_json = action_plan_to_json(repaired_case_plan)
            action_plan = compose_action_plan_with_setup(
                setup_action_dsl,
                repaired_case_plan,
                contract_text=contract_text,
            )
            action_plan = normalize_runtime_action_plan(action_plan)
        except ValueError as exc:
            return GeneratedTestResult(
                success=False,
                summary="Generator high-risk DSL repair did not produce a valid Action DSL.",
                code=code,
                action_dsl=dsl_json,
                raw_output=raw_output,
                steps=steps,
                locator_risk_summary=risk_summary(risk_findings),
                error=f"{risk_error}\nRisk repair DSL validation failed: {exc}",
            )
        dsl_json = action_plan_to_json(action_plan)
        metadata = action_plan_metadata(action_plan)
        code = render_playwright_test(task, action_plan, planner_context=approved_plan)
        risk_findings = analyze_generator_risks(
            action_plan,
            code,
            approved_plan,
            requirement_text=task.instruction,
        )
        risk_error = format_blocking_risk_error(risk_findings)
        if risk_error:
            return GeneratedTestResult(
                success=False,
                summary="Generator refused to hand a high-risk locator artifact to Runner.",
                code=code,
                action_dsl=dsl_json,
                raw_output=raw_output,
                steps=[*steps, "Generator G001-G013 checks still failed after one DSL-level repair."],
                locator_risk_summary=risk_summary(risk_findings),
                business_context_variables=list(metadata.get("business_context_variables", [])),
                required_helpers=list(metadata.get("required_helpers", [])),
                error=risk_error,
            )
        steps.append("Generator repaired the Action DSL and passed G001-G013 checks without a TS-level patch.")
    else:
        steps.append("Generator G001-G013 static checks found no blocking locator/data-contract risk.")
    rendered_validation_error = _validate_rendered_code(code, business_context=task.instruction)
    if rendered_validation_error:
        return GeneratedTestResult(
            success=False,
            summary="Generator rendered code that Runner would reject.",
            code=code,
            action_dsl=dsl_json,
            raw_output=raw_output,
            steps=[*steps, "Generator rendered deterministic Playwright Test code, but preflight validation failed."],
            error=rendered_validation_error,
        )

    steps.extend(
        [
            "Generator validated the Action DSL with the Pydantic schema.",
            "Generator rendered deterministic Playwright Test code using shared helpers.",
        ]
    )

    live_checks: list[str] = []
    if verify_with_runner:
        steps.append("Generator live verification is enabled; running the rendered Playwright Test once before handing it to Runner.")
        live_result = run_playwright_runner(
            generated_code=code,
            initial_url=task.initial_url,
            case_id=case_id,
            instruction=task.instruction,
            browser_headless=browser_headless,
        )
        if live_result.success:
            steps.append("Generator live verification PASS: rendered code executed successfully once.")
            live_checks.append("Generator live verification passed with Playwright Runner.")
        else:
            steps.append("Generator live verification failed; requesting one focused DSL repair attempt.")
            repair_response = await model.ainvoke(
                [
                    SystemMessage(content=GENERATOR_SYSTEM_PROMPT),
                    HumanMessage(
                        content=_build_live_repair_message(
                            task,
                            approved_plan,
                            case_dsl_json,
                            live_result,
                            setup_context=setup_context,
                            generation_context=generation_context,
                            recovery_dossier=recovery_dossier,
                        )
                    ),
                ]
            )
            repair_model_output = _message_text(repair_response).strip()
            repair_output = redact_sensitive_text(repair_model_output)
            raw_output = f"{raw_output}\n\n--- Live verification DSL repair attempt ---\n\n{repair_output}"
            try:
                repaired_action_plan = parse_action_plan_json(repair_model_output)
            except ValueError as repair_error:
                return GeneratedTestResult(
                    success=False,
                    summary="Generator live verification failed and DSL repair did not produce valid JSON.",
                    code=code,
                    action_dsl=dsl_json,
                    raw_output=raw_output,
                    steps=steps,
                    error=f"Live verification failed: {live_result.summary or live_result.error}\nDSL repair failed: {repair_error}",
                )

            action_plan = repaired_action_plan
            action_plan = _align_action_plan_with_planner_contract(
                contract_text,
                action_plan,
                setup_action_dsl=setup_action_dsl,
            )
            action_plan = _enforce_instruction_scope(
                task,
                action_plan,
                setup_action_dsl=setup_action_dsl,
            )
            case_dsl_json = action_plan_to_json(action_plan)
            try:
                action_plan = compose_action_plan_with_setup(setup_action_dsl, action_plan, contract_text=contract_text)
            except ValueError as exc:
                return GeneratedTestResult(
                    success=False,
                    summary="Generator live repair could not compose the shared setup route Action DSL.",
                    code=code,
                    action_dsl=dsl_json,
                    raw_output=raw_output,
                    steps=steps,
                    error=f"Setup Action DSL validation failed: {exc}",
                )
            action_plan = normalize_runtime_action_plan(action_plan)
            contract_notes = [note for note in action_plan.notes if note.startswith("Contract normalizer")]
            steps.extend(contract_notes)
            if setup_action_dsl.strip():
                steps.append("Generator prepended the verified shared setup route Action DSL after live DSL repair.")
            dsl_json = action_plan_to_json(action_plan)
            metadata = action_plan_metadata(action_plan)
            code = render_playwright_test(task, action_plan, planner_context=approved_plan)
            rendered_validation_error = _validate_rendered_code(code, business_context=task.instruction)
            if rendered_validation_error:
                return GeneratedTestResult(
                    success=False,
                    summary="Generator live repair rendered code that Runner would reject.",
                    code=code,
                    action_dsl=dsl_json,
                    raw_output=raw_output,
                    steps=[*steps, "Generator live DSL repair rendered code, but preflight validation failed."],
                    error=rendered_validation_error,
                )

            retry_result = run_playwright_runner(
                generated_code=code,
                initial_url=task.initial_url,
                case_id=case_id,
                instruction=task.instruction,
                browser_headless=browser_headless,
            )
            if retry_result.success:
                steps.append("Generator live verification PASS after one DSL repair attempt.")
                live_checks.append("Generator live verification passed after one DSL repair attempt.")
            else:
                steps.append("Generator live verification still failed after one DSL repair attempt.")
                return GeneratedTestResult(
                    success=False,
                    summary="Generator produced code, but live verification failed.",
                    code=code,
                    action_dsl=dsl_json,
                    raw_output=raw_output,
                    steps=steps,
                    error=_runner_failure_context(retry_result),
                )

    steps.append("Generator PASS means DSL and code generation succeeded; Runner PASS is still required for the real test result.")

    risk_findings = analyze_generator_risks(
        action_plan,
        code,
        approved_plan,
        requirement_text=task.instruction,
    )
    metadata = action_plan_metadata(action_plan)

    return GeneratedTestResult(
        success=True,
        summary="Generator produced schema-valid Action DSL and helper-based Playwright Test code.",
        code=code,
        action_dsl=dsl_json,
        raw_output=raw_output,
        steps=steps,
        locator_decisions=[
            "No MCP snapshot refs, CSS selectors, XPath, or DOM paths were persisted.",
            "Table row operations are delegated to clickTableRowAction when present.",
            "Dialog/drawer checks and closes are delegated to modal helpers when present.",
        ],
        assertion_checks=[
            "Action DSL passed schema validation.",
            f"Action count: {metadata['step_count']}.",
            f"Actions: {', '.join(metadata['actions'])}.",
            *capability_advisories,
            *live_checks,
        ],
        locator_risk_summary=risk_summary(risk_findings),
        business_context_variables=list(metadata.get("business_context_variables", [])),
        required_helpers=list(metadata.get("required_helpers", [])),
    )

def _instruction_is_observation_only(instruction: str) -> bool:
    text = re.sub(r"\s+", " ", instruction.strip()).lower()
    if not text:
        return False
    observation_markers = (
        "loaded",
        "loads",
        "reachable",
        "available",
        "interactive",
        "homepage",
        "page opens",
        "visit target",
        "navigate to",
        "\u6210\u529f\u52a0\u8f7d",
        "\u6b63\u5e38\u52a0\u8f7d",
        "\u6b63\u5e38\u6253\u5f00",
        "\u53ef\u8bbf\u95ee",
        "\u53ef\u4ea4\u4e92",
        "\u9996\u9875",
        "\u8bbf\u95ee\u76ee\u6807",
        "\u6253\u5f00\u76ee\u6807",
    )
    # Page-state descriptions are not requests to perform authentication. For
    # example, "record the visible state if redirected to a login page" is
    # still an observation-only goal. Remove those noun phrases before looking
    # for explicit interaction verbs; real login or password-entry requests
    # retain another interaction marker and stay interactive.
    interaction_text = re.sub(
        r"\b(?:login|log[ -]?in|sign[ -]?in)\s+pages?\b"
        r"|(?:\u4e1a\u52a1)?\u767b\u5f55(?:\u9875\u9762|\u9875)",
        " ",
        text,
        flags=re.I,
    )
    if not any(marker in text for marker in observation_markers):
        return False
    interaction_patterns = (
        r"\b(?:click|fill|type|enter|search|select|choose|submit|save|create|add|edit|update|delete|remove|upload|download|login|log\s+in|sign\s+in|press)\b",
        r"\bopen\s+(?:menu|dialog|modal|drawer|tab|record|details?)\b",
        r"\u70b9\u51fb|\u586b\u5199|\u8f93\u5165(?!\u6846)|\u641c\u7d22|\u67e5\u8be2|\u9009\u62e9|\u63d0\u4ea4|\u4fdd\u5b58|\u521b\u5efa|\u65b0\u589e|\u7f16\u8f91|\u4fee\u6539|\u5220\u9664|\u79fb\u9664|\u4e0a\u4f20|\u4e0b\u8f7d|\u767b\u5f55|\u6309\u4e0b|\u6253\u5f00.{0,8}(?:\u83dc\u5355|\u5f39\u7a97|\u5bf9\u8bdd\u6846|\u62bd\u5c49|\u6807\u7b7e|\u8be6\u60c5)",
    )
    return not any(re.search(pattern, interaction_text, flags=re.I) for pattern in interaction_patterns)


def _instruction_contains_assertion_text(instruction: str, value: str) -> bool:
    marker = re.sub(r"\s+", " ", value.strip()).lower()
    corpus = re.sub(r"\s+", " ", instruction.strip()).lower()
    return len(marker) >= 2 and marker in corpus


def _preserve_manifest_visible_assertions(
    task: TestTask,
    action_plan: ActionPlan,
    *,
    setup_action_dsl: str = "",
) -> ActionPlan:
    """Restore explicit visible postconditions omitted by a model candidate.

    This is not an invented assertion: candidates come only from protected
    values attached to an explicit requirement assertion such as "应显示" or
    "should contain". The immutable Runner gate would reject the same omission
    later; repairing it while the plan is still structured keeps ownership in
    Generator and avoids a pointless browser/Healer loop.
    """

    from .healing import build_immutable_expectation_manifest

    manifest = build_immutable_expectation_manifest(requirement=task.instruction)
    negative_values = {
        value
        for expectation in manifest.required_assertions
        if expectation.kind == "negative-visibility"
        for value in expectation.protected_values
    }
    if negative_values:
        filtered_steps: list[object] = []
        for step in action_plan.steps:
            if isinstance(step, ExpectTextVisible) and step.text in negative_values:
                filtered_steps.append(
                    ExpectTextNotVisible(
                        action="expect_text_not_visible",
                        texts=[step.text],
                    )
                )
                continue
            if isinstance(step, (ExpectAnyTextVisible, ExpectPageOrPanelContains)):
                texts = [text for text in step.texts if text not in negative_values]
                removed_negative = [text for text in step.texts if text in negative_values]
                if removed_negative:
                    filtered_steps.append(
                        ExpectTextNotVisible(
                            action="expect_text_not_visible",
                            texts=removed_negative,
                        )
                    )
                if not texts:
                    continue
                if texts != step.texts:
                    step = step.model_copy(update={"texts": texts})
            filtered_steps.append(step)
        action_plan = ActionPlan(
            steps=filtered_steps,
            notes=[
                *action_plan.notes,
                "Contract normalizer converted positive assertions that inverted an explicit negative expectation.",
            ],
        )
    assertion_types = (
        ExpectTextVisible,
        ExpectTextNotVisible,
        ExpectAnyTextVisible,
        ExpectPageOrPanelContains,
    )
    assertion_steps = [
        step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)
        for step in action_plan.steps
        if isinstance(step, assertion_types)
    ]
    if setup_action_dsl.strip():
        try:
            setup_plan = parse_action_plan_json(setup_action_dsl)
        except ValueError:
            setup_plan = ActionPlan()
        assertion_steps.extend(
            step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)
            for step in setup_plan.steps
            if isinstance(step, assertion_types)
        )
    existing_assertions = json.dumps(assertion_steps, ensure_ascii=False)
    restorations: list[tuple[object, bool, list[str]]] = []
    visible_semantics = re.compile(
        r"出现|显示|包含|可见|呈现|\b(?:visible|contains?|appears?|shows?|displayed)\b",
        flags=re.I,
    )
    for expectation in manifest.required_assertions:
        if not expectation.protected_values or not visible_semantics.search(expectation.text):
            continue
        for protected in expectation.protected_values:
            alternatives = [
                part.strip(" \t\r\n、,，|/;；\"'“”‘’")
                for part in re.split(r"\s*(?:[、,，|/;；]|\bor\b|或)\s*", protected, flags=re.I)
                if part.strip(" \t\r\n、,，|/;；\"'“”‘’")
            ]
            candidates = [value for value in (alternatives or [protected.strip()]) if len(value) >= 2]
            if not candidates or all(value in existing_assertions for value in candidates):
                continue
            if expectation.kind == "negative-visibility":
                restored_assertion: object = ExpectTextNotVisible(
                    action="expect_text_not_visible",
                    texts=candidates,
                )
            else:
                restored_assertion = (
                    ExpectAnyTextVisible(action="expect_any_text_visible", texts=candidates)
                    if len(candidates) > 1
                    else ExpectTextVisible(action="expect_text_visible", text=candidates[0])
                )
            authentication_relative = bool(
                re.search(
                    r"登录|登陆|认证|\b(?:after\s+(?:log\s*in|login|sign\s*in)|authenticated)\b",
                    expectation.text,
                    flags=re.I,
                )
            )
            restorations.append((restored_assertion, authentication_relative, candidates))
            existing_assertions += json.dumps(
                restored_assertion.model_dump(by_alias=True, exclude_none=True, exclude_unset=True),
                ensure_ascii=False,
            )
    if not restorations:
        return action_plan

    steps = list(action_plan.steps)
    for restored_assertion, authentication_relative, candidates in restorations:
        insert_at = next(
            (index for index, step in enumerate(steps) if isinstance(step, TakeEvidenceScreenshot)),
            len(steps),
        )
        if authentication_relative:
            login_indexes = [
                index for index, step in enumerate(steps) if isinstance(step, LoginWithFields)
            ]
            if login_indexes:
                insert_at = login_indexes[-1] + 1
                while insert_at < len(steps) and isinstance(
                    steps[insert_at],
                    assertion_types,
                ):
                    insert_at += 1
        else:
            matching_actions = [
                index
                for index, step in enumerate(steps)
                if not isinstance(step, (*assertion_types, TakeEvidenceScreenshot))
                and any(
                    candidate in step.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True)
                    for candidate in candidates
                )
            ]
            if matching_actions:
                matched_index = matching_actions[-1]
                matched_step = steps[matched_index]
                control_label = str(getattr(matched_step, "label", "") or "")
                assertion_describes_input_surface = isinstance(
                    matched_step,
                    (Search, SearchAndSelect, FillField, FillRichText, SelectOption),
                ) and any(candidate in control_label for candidate in candidates)
                insert_at = matched_index if assertion_describes_input_surface else matched_index + 1
                if not assertion_describes_input_surface:
                    while insert_at < len(steps) and isinstance(steps[insert_at], assertion_types):
                        insert_at += 1
            elif setup_action_dsl.strip():
                # The case plan begins immediately after the deterministic
                # prerequisite prefix. A setup-adjacent checkpoint that has no
                # target action belongs at this boundary, never at the end of
                # an unrelated child workflow.
                insert_at = 0
                while insert_at < len(steps) and isinstance(steps[insert_at], assertion_types):
                    insert_at += 1
        steps.insert(insert_at, restored_assertion)
    return ActionPlan(
        steps=steps,
        notes=[
            *action_plan.notes,
            "Contract normalizer restored explicit visible business postconditions protected by the immutable requirement Manifest.",
        ],
    )


def _enforce_instruction_scope(
    task: TestTask,
    action_plan: ActionPlan,
    *,
    setup_action_dsl: str = "",
) -> ActionPlan:
    """Keep generated actions and assertions inside the original user contract."""
    instruction_lower = task.instruction.lower()
    detail_requested = bool(
        re.search(r"details?|order details?|view details?|\u8be6\u60c5|\u67e5\u770b\u8be6\u60c5|\u8ba2\u5355\u8be6\u60c5|\u8ba2\u5355\u4fe1\u606f", instruction_lower)
    )
    scoped_plan = action_plan
    if not detail_requested:
        generic_detail_markers = {
            "详情",
            "查看详情",
            "订单详情",
            "订单信息",
            "details",
            "view details",
            "order details",
            "order information",
        }
        filtered_steps: list[object] = []
        changed = False
        for step in action_plan.steps:
            if isinstance(step, ExpectPageOrPanelContains):
                texts = [text for text in step.texts if text.strip().lower() not in {item.lower() for item in generic_detail_markers}]
                if len(texts) != len(step.texts):
                    changed = True
                if texts:
                    filtered_steps.append(step.model_copy(update={"texts": texts}))
                elif not step.texts:
                    filtered_steps.append(step)
            else:
                filtered_steps.append(step)
        if changed:
            scoped_plan = ActionPlan(
                steps=filtered_steps,
                notes=[
                    *action_plan.notes,
                    "Contract normalizer removed generic detail/order-detail assertions not requested by the original user goal.",
                ],
            )

    if not _instruction_is_observation_only(task.instruction):
        return _preserve_manifest_visible_assertions(
            task,
            scoped_plan,
            setup_action_dsl=setup_action_dsl,
        )

    action_plan = scoped_plan

    explicit_assertions: list[object] = []
    screenshots: list[TakeEvidenceScreenshot] = []
    for step in action_plan.steps:
        if isinstance(step, TakeEvidenceScreenshot):
            screenshots.append(step)
        elif isinstance(step, ExpectTextVisible) and _instruction_contains_assertion_text(
            task.instruction, step.text
        ):
            explicit_assertions.append(step)
        elif isinstance(step, ExpectTextNotVisible):
            texts = [
                text
                for text in step.texts
                if _instruction_contains_assertion_text(task.instruction, text)
            ]
            if texts:
                explicit_assertions.append(
                    ExpectTextNotVisible(
                        action="expect_text_not_visible",
                        texts=texts,
                        timeout=step.timeout,
                    )
                )
        elif isinstance(step, ExpectAnyTextVisible):
            texts = [
                text
                for text in step.texts
                if _instruction_contains_assertion_text(task.instruction, text)
            ]
            if texts:
                explicit_assertions.append(
                    ExpectAnyTextVisible(action="expect_any_text_visible", texts=texts)
                )
        elif isinstance(step, ExpectPageOrPanelContains):
            texts = [
                text
                for text in step.texts
                if _instruction_contains_assertion_text(task.instruction, text)
            ]
            if texts:
                explicit_assertions.append(
                    ExpectPageOrPanelContains(
                        action="expect_page_or_panel_contains",
                        texts=texts,
                        timeout=step.timeout,
                    )
                )

    scoped_steps: list[object] = []
    hostname = urlsplit(task.initial_url or "").hostname or ""
    if hostname:
        scoped_steps.append(ExpectUrlContains(action="expect_url_contains", text=hostname))
    scoped_steps.append(ExpectPageInteractive(action="expect_page_interactive"))
    scoped_steps.extend(explicit_assertions)
    scoped_steps.extend(screenshots)

    observation_plan = ActionPlan(
        steps=scoped_steps,
        notes=[
            *action_plan.notes,
            "Contract normalizer removed unrequested click/fill/search and dynamic-content assertions from an observation-only page goal.",
        ],
    )
    return observation_plan
