"""Healer Agent for analyzing failures and repairing generated test code."""

from __future__ import annotations

import hashlib
import json
import re

from langchain_core.messages import HumanMessage, SystemMessage

from .action_codegen import render_playwright_test
from .action_schema import action_plan_to_json, parse_action_plan_json
from .context_budget import (
    ContextBudgetResult,
    build_healer_context,
    compact_previous_output,
    context_budget_step,
)
from .detail_contract import (
    code_uses_modal_only_detail_oracle,
    detail_presentation_evidence,
    normalize_detail_presentation_actions,
)
from .post_login_contract import (
    code_has_login_exit_assertion,
    post_login_choice_labels,
    post_login_choice_prompt_visible,
    post_login_intermediate_failure,
    post_login_intermediate_state_visible,
)
from .healer_strategy import (
    failure_requires_behavior_delta,
    next_repair_layer,
    repair_layer_allowed,
    repair_layer_for_patches,
    repair_progress_from_history,
    repair_progress_hints,
    repair_action_plan_from_failure,
    repair_action_plan_with_patches,
    select_repair_strategy,
    strategy_hints,
)
from .healing import (
    build_local_ts_patch,
    build_structured_action_patch,
    healing_patch_fingerprint,
    healing_input_dict,
    local_ts_patch_is_bounded,
    local_ts_patch_matches_failure,
    validate_immutable_expectations,
)
from .runner import (
    CAPTCHA_MFA_BLOCKER_PATTERN,
    validate_generated_code_for_runner,
    validate_generated_code_syntax_for_runner,
)
from .search_contract import recovery_behavior_fingerprint, search_result_selection_stalled
from .safety import redact_sensitive_text
from .schemas import (
    DslPatch,
    ExecutionResult,
    FailureContext,
    HealAttempt,
    HealerRunResult,
    HelperArgsPatch,
    HealingInput,
    HealingPatch,
    TestPlan,
    TestTask,
    TsPatch,
)


RECOVERABLE_MARKERS = (
    "stale",
    "timeout",
    "timed out",
    "not found",
    "strict mode violation",
    "locator",
    "element",
    "snapshot",
    "detached",
    "visible",
    "final_status",
    "cannot be trusted",
    "incomplete",
)

FAILED_TOOL_STEP_MARKERS = (
    " failed:",
    "not available",
    "tool blocked",
    "tool returned failure",
)

MAX_HEALER_REPAIR_ATTEMPTS = 3


HEALER_SYSTEM_PROMPT = """You are the Healer Agent in a Playwright testing workflow.

Your job is to repair or harden the generated Playwright Test spec after a deterministic Runner failure or human review.
Think like a senior QA automation engineer reading a compact Runner failure dossier: first failure,
relevant log excerpts, artifact inventory, trace/screenshot/video paths, and relevant code excerpts.

Rules:
- Do not claim the test passed or execute the final candidate yourself; Runner owns PASS/FAIL.
- Consume the controlled activePage re-exploration, ARIA snapshot, table/header scan, page list, and trace/network evidence in HealingInput. If that evidence is absent, do not guess a locator; request another controlled re-exploration strategy in the structured repair history.
- Do not claim the business test passed. Only the deterministic Runner can produce the final PASS/FAIL.
- Preserve the intent of the approved test plan.
- Prefer deterministic shared helpers for menus, tables, dialogs, drawers, screenshots, and login.
- If Runner evidence proves a shared capability is too strict or waits for the wrong page state, repair through the existing Action DSL/shared capability and deterministic renderer first. Do not ask the tester to edit helpers or code; only use a bounded test-local fallback when the observed behavior cannot yet be represented by the registry, and keep that fallback inside the automatically returned spec.
- Keep importing shared helpers from '../helpers'.
- Return a complete executable Playwright spec, including imports and at least one test(...); the Healer runtime will derive and persist the bounded structured Patch from your candidate.
- Import Playwright only from '@playwright/test'. Never import from 'playwright/spec', 'playwright/test', or helper packages that do not exist in this repo.
- Do not return only a patch, diff, helper-only snippet, or partial replacement. The complete candidate and structured case-local Patch are both required internally.
- Do not include Markdown fences inside the code block content.
- Do not copy <redacted> placeholders into code. Use process.env.TEST_USERNAME and process.env.TEST_PASSWORD for credentials.
- Fix invalid DSL assumptions, helper parameters, brittle generic locators, missing waits, weak assertions, missing final verification, and unsafe assumptions.
- Always repair in this order: (1) DSL parameters, (2) shared Helper call parameters, (3) verified aliases/capabilities, (4) a small local Playwright change, and only then (5) a larger TypeScript rewrite.
- Consume Runner structured failure diagnostics and candidate lists before natural-language log guesses.
- For LOCATOR_HIDDEN/WRONG_CANDIDATE/AMBIGUOUS, add semantic scope, role, exact name, or target business row; never repair by selecting first/last/nth. The only repeated-list exception is when the immutable requirement or approved Planner explicitly permits any one matching item: then use click_text/clickTextAndMaybeSwitchPage with observed scopeText plus allowAny:true, never an unscoped positional locator.
- For TEXT_ALIAS_MISMATCH, repair the semantic action/accepted aliases inside the unique target row.
- For TABLE_ROW_NOT_FOUND or BUSINESS_CONTEXT_MISSING, preserve the required field semantics for any number, ID, name, code, or other business value. Use only a Planner-observed value with field/source/evidence or a controlled Run Context producer. Never invent/hardcode data, substitute an ordinary environment variable, accept an empty fallback, or fall back to whole-row text or an unrequested position. If evidence is absent, request Planner re-exploration or TEST_DATA_REQUIRED; Healer cannot manufacture the value.
- For TABLE_COLUMN_NOT_FOUND, repair the structured RowMatch column from observed visible headers while preserving operator/value; never weaken it into whole-row contains.
- For PORTAL_SELECTION_REQUIRED, AUTH_STATE_NOT_READY, NAVIGATION_NOT_COMPLETED, or PRECONDITION_NOT_MET, restore the execution context and replay the original failed action; never weaken the locator or expose the downstream missing-field symptom as the primary failure.
- Do not blindly loosen assertions.
- If no failure log is provided, perform a preflight hardening review.
- Treat the Runner failure dossier as the source of truth. Prefer concrete evidence from Playwright
  error-context snapshots, stack traces, and stdout/stderr over guessing.
- Before editing, identify the first failing action/assertion, the page state at failure time, and whether
  the old code waited for the wrong thing, clicked the wrong target, used a brittle locator, or asserted the
  wrong business result.
- If auto-heal history is present, do not repeat a repair that already failed. Explain what changed from
  the previous attempt.
- A repeated failure fingerprint after a genuinely different executable candidate is evidence that the last repair layer was insufficient, not an instruction to return the same patch or stop immediately. Use repair history to escalate to the next bounded layer while preserving the failed business action. If the prior candidate was behaviorally equivalent, reject it and choose a different strategy before Runner is called again.
- Immutable expectations and explicit business targets in HealingInput are read-only. Never change expected status/amount/API result, requested record, or requested business action.
- Shared helpers are frozen in P0-Final. Never propose edits to tests/helpers/*.ts; use DSL, helper arguments, or a bounded current-spec patch.

Repair playbook:
- When Playwright says "No tests found", first look for a preceding SyntaxError. Fix the syntax error; do not treat it as an empty test suite.
- When code contains `<redacted>` in executable TypeScript, replace credential placeholders with `process.env.TEST_USERNAME || ''` and `process.env.TEST_PASSWORD || ''`.
- When `getByPlaceholder(...)` matches both a wrapper and nested controls, intersect with the typed input/textarea and require one visible enabled candidate; do not keep an ambiguous locator or select by DOM order.
- Do not replace the requested business flow with a test that merely documents a captcha/login blocker when fixed runtime credentials or TEST_CAPTCHA are available.
- When current accessibility evidence contains an explicit post-login chooser prompt plus visible choice controls while the login form remains mounted, login has reached the next state. Do not wait for the form to disappear. Continue only with a destination that is named by the immutable Requirement, approved Planner, or Action DSL and is also visible in the latest evidence; never choose the first option or invent a label.
- If that structurally proven post-login chooser is visible while the URL still contains `/login`, do not use `expect(page).not.toHaveURL(...login...)` as the gate. Select the intended evidence-backed destination first, then verify the resulting business state. A timeout-only or assertion-only edit is not a repair.
- If the stack trace shows a shared helper blocked progress and the page snapshot proves the next UI state already exists, do not blindly repeat that call. Prefer a supported helper/Action DSL variant, then use a bounded automatic fallback in the returned spec if necessary. Never turn the repair into a tester instruction to modify the codebase.
- When a visible card or tile is not exposed as a role=button/menuitem, click the visible text or the nearest clickable card through text-based locators, then wait for the next business page marker.
- When a right-bottom assistant/customer-service/guide widget or popup blocks clicks, use `dismissObstructiveOverlays(page)` before the blocked interaction instead of adding page-specific sleeps.
- When an app entry opens a new browser page/tab and later assertions keep checking the old page, use `clickTextAndMaybeSwitchPage(page, text)` and continue with the returned page variable.
- When Runner evidence shows a search field containing the query and a same-name cursor/pointer result still visible, the search succeeded but selection did not. Use searchAndSelectResult(page, { label, value, resultText }) and require verified page/tab/content change. Do not repair this by changing only assertions, detail keywords, or timeouts.
- When a table row action fails, keep `clickTableRowAction` and repair its column-value, business-key, multi-column, or explicitly requested position RowMatch. Remove only disproven table hints; do not select a global action button or fixed DOM index.
- When a modal/drawer assertion fails, accept common dialog/drawer containers and verify user-requested business text, not cosmetic headings.
- When a detail/view action succeeds but the snapshot shows breadcrumb, selected tab/tabpanel, or readonly business fields on the current page, the old modal-only oracle is wrong. Use expectPageOrPanelContains(page, [...]); do not keep a locator limited to modal/drawer CSS.
- For detail content assertions, use only an observed detail page title, observed detail body text, or an observed detail URL fragment. The clicked control label (查看详情/查看/详情/View details) is not detail content and must never be combined into the all-of assertion.
- When that shape-agnostic detail flow must be closed or left, use `returnFromDetail(page, ...)`, which handles modal/drawer, child page, visible return controls, and browser history.
- When the requirement asks to close an opened modal/drawer and verify it closed, import and use `closeModal(page, { title })` followed by `expectModalClosed(page, { title })`; do not rely on visible text "关闭" because many products expose only an X icon.
- When TodoMVC completion fails because code clicks item text, use todo helpers that tick the checkbox.

Return:
1. `Diagnosis:` one concise natural-language explanation of why the failure happened.
2. One fenced ```ts code block containing the repaired Playwright test.
3. `Fix summary:` one concise natural-language summary of what changed and that the generated test code has been repaired. Tell the user Runner must be rerun for final PASS/FAIL.
"""


def build_failure_context(execution: ExecutionResult) -> FailureContext:
    failed_steps = [
        step
        for step in execution.steps
        if any(marker in step.lower() for marker in FAILED_TOOL_STEP_MARKERS)
    ]
    return FailureContext(
        summary=execution.summary,
        error=execution.error or execution.summary,
        failed_steps=failed_steps,
        last_steps=execution.steps[-8:],
    )


def analyze_failure(task: TestTask, plan: TestPlan, failure: FailureContext) -> HealAttempt:
    error_text = f"{failure.error}\n{failure.summary}".lower()
    can_retry = any(marker in error_text for marker in RECOVERABLE_MARKERS)

    if not can_retry:
        return HealAttempt(
            can_retry=False,
            reason="The failure does not look like a recoverable locator, timing, or page-state issue.",
        )

    revised_instruction = (
        f"{task.instruction.strip()}\n\n"
        "Retry guidance: take a fresh browser_snapshot first, do not reuse stale element refs, wait for the relevant UI state to stabilize, "
        "and choose the most specific accessible element that matches the target action."
    )

    return HealAttempt(
        can_retry=True,
        reason="The failure appears recoverable by refreshing page state, locator refs, or wait timing.",
        revised_instruction=revised_instruction,
    )

def _extract_code_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    for match in re.finditer(r"```(?P<lang>[^\r\n`]*)\s*(?P<code>.*?)```", text, flags=re.S | re.I):
        language = match.group("lang").strip().lower()
        if language and language not in {"ts", "typescript", "js", "javascript"}:
            continue
        code = match.group("code").strip()
        if code:
            blocks.append(code)
    return blocks


def _text_without_code_blocks(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.S).strip()


def _extract_section(text: str, heading: str) -> str:
    body = _text_without_code_blocks(text)
    pattern = re.compile(
        rf"(?im)^\s*(?:#+\s*)?{re.escape(heading)}\s*[:：]?\s*(.*?)(?=^\s*(?:#+\s*)?(?:Diagnosis|Fix summary|Change summary|修复摘要|诊断)\s*[:：]|\Z)",
        flags=re.S,
    )
    match = pattern.search(body)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip(" -\n\t")


def _first_nonempty_line_without_code(text: str) -> str:
    for line in _text_without_code_blocks(text).splitlines():
        stripped = line.strip(" -\t")
        if stripped:
            return stripped
    return ""


def _extract_healer_summary_parts(text: str) -> tuple[str, str]:
    diagnosis = (
        _extract_section(text, "Diagnosis")
        or _extract_section(text, "诊断")
        or _first_nonempty_line_without_code(text)
    )
    change_summary = (
        _extract_section(text, "Fix summary")
        or _extract_section(text, "Change summary")
        or _extract_section(text, "修复摘要")
    )
    return diagnosis[:1200], change_summary[:1200]


def _visible_choice_labels(failure_context: str) -> list[str]:
    return post_login_choice_labels(failure_context)

def _is_choice_prompt_or_auth_label(label: str) -> bool:
    return post_login_choice_prompt_visible(label) or bool(
        re.search(
            r"^(?:login|log\s*in|sign\s*in|登录|登陆|用户名登录|手机号登录|手机登录|密码|验证码|加载失败)$",
            label,
            flags=re.I,
        )
    )


def _intended_post_login_choice(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str,
    failure_context: str,
) -> str:
    """Select only a destination that is both intended and visible in evidence."""

    dsl_intent = ""
    if action_dsl.strip():
        try:
            parsed = parse_action_plan_json(action_dsl)
        except ValueError:
            pass
        else:
            dsl_intent = "\n".join(
                str(getattr(step, "text", "") or "")
                for step in parsed.steps
                if str(getattr(step, "action", "") or "")
                in {"click_text", "click_menu_item", "click_sidebar_item"}
            )

    sources = (
        (dsl_intent.lower(), 3),
        ((approved_plan or "").lower(), 2),
        ((task.instruction or "").lower(), 1),
    )
    ranked: list[tuple[int, int, str]] = []
    for evidence_order, label in enumerate(_visible_choice_labels(failure_context)):
        if _is_choice_prompt_or_auth_label(label):
            continue
        normalized = label.lower()
        score = max((weight for source, weight in sources if normalized in source), default=0)
        if score:
            ranked.append((score, -evidence_order, label))
    if not ranked:
        return ""
    ranked.sort(reverse=True)
    return ranked[0][2]


def _helper_import_with(code: str, helper_name: str) -> str:
    pattern = re.compile(
        r"import\s*\{(?P<body>[\s\S]*?)\}\s*from\s*(['\"])\.\./helpers\2;",
        flags=re.I,
    )
    match = pattern.search(code)
    if not match:
        return code
    body = match.group("body").rstrip()
    if re.search(rf"\b{re.escape(helper_name)}\b", body):
        return code
    separator = "\n" if "\n" in body else " "
    comma = "" if body.endswith(",") else ","
    addition = f"{comma}{separator}  {helper_name},"
    return code[: match.start("body")] + body + addition + code[match.end("body") :]


def _login_url_gate_match(code: str) -> re.Match[str] | None:
    return re.search(
        r"(?P<indent>^[ \t]*)await\s+expect\(\s*(?P<page>[A-Za-z_$][\w$]*)\s*\)\s*"
        r"\.not\s*\.toHaveURL\s*\((?P<args>[^;]*?login[^;]*?)\)\s*;",
        code or "",
        flags=re.I | re.M,
    )


def _code_selects_choice_before_login_url_gate(code: str, choice: str) -> bool:
    gate = _login_url_gate_match(code)
    if not gate or not choice:
        return False
    prefix = code[: gate.start()]
    return bool(
        re.search(
            rf"(?:clickTextAndMaybeSwitchPage|clickMenuItem|clickSidebarItem)\s*\([^;]*{re.escape(choice)}",
            prefix,
            flags=re.I | re.S,
        )
    )


def _code_selects_visible_choice_before_login_url_gate(code: str, failure_context: str) -> bool:
    return any(
        _code_selects_choice_before_login_url_gate(code, label)
        for label in _visible_choice_labels(failure_context)
        if not _is_choice_prompt_or_auth_label(label)
    )


def _repair_post_login_intermediate_code(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str,
    generated_code: str,
    failure_context: str,
) -> tuple[str, str]:
    if not post_login_intermediate_failure(failure_context):
        return generated_code, ""
    choice = _intended_post_login_choice(
        task=task,
        approved_plan=approved_plan,
        action_dsl=action_dsl,
        failure_context=failure_context,
    )
    gate = _login_url_gate_match(generated_code)
    if not choice or not gate or _code_selects_choice_before_login_url_gate(generated_code, choice):
        return generated_code, ""
    page_var = gate.group("page")
    if not re.search(rf"\blet\s+{re.escape(page_var)}\b", generated_code):
        return generated_code, ""

    choice_literal = json.dumps(choice, ensure_ascii=False)
    click_line = (
        f"{gate.group('indent')}{page_var} = await clickTextAndMaybeSwitchPage("
        f"{page_var}, {choice_literal});\n"
    )
    repaired = generated_code[: gate.start()] + click_line + generated_code[gate.start() :]
    repaired = _helper_import_with(repaired, "clickTextAndMaybeSwitchPage")
    return repaired, choice


def _failure_has_post_login_chooser(failure_context: str) -> bool:
    return post_login_intermediate_state_visible(failure_context)


def _login_helper_blocked_after_chooser_visible(failure_context: str) -> bool:
    text = failure_context.lower()
    return (
        _failure_has_post_login_chooser(failure_context)
        and (
            "login did not" in text
            or "login form is still visible" in text
            or "post-login state" in text
            or "helpers\\login.ts" in text
            or "helpers/login.ts" in text
        )
    )


def _menu_helper_failed_for_visible_business_item(failure_context: str) -> bool:
    text = failure_context.lower()
    has_visible_semantic_target = bool(
        re.search(
            r"(?im)^\s*-\s*(?:button|link|menuitem|tab|generic)\s+[\"“][^\"”\n]{1,80}[\"”]",
            failure_context or "",
        )
    )
    return (
        "could not find visible element" in text
        and ("menu item" in text or "sidebar" in text)
        and has_visible_semantic_target
    )


def _build_repair_hints(failure_context: str) -> list[str]:
    text = failure_context.lower()
    hints: list[str] = strategy_hints(failure_context)
    if "no tests found" in text and "syntaxerror" in text:
        hints.append("The apparent 'No tests found' is likely caused by a SyntaxError before discovery. Fix the TypeScript syntax first.")
    if "<redacted>" in failure_context:
        hints.append("Executable code contains <redacted>; replace it with process.env credentials, not literal placeholders.")
    if _login_helper_blocked_after_chooser_visible(failure_context):
        hints.append(
            "The latest accessibility snapshot proves a post-login chooser is visible while the login form remains mounted. "
            "Treat it as the next authenticated state and select only the visible destination supported by Requirement, Planner, or Action DSL evidence."
        )
    if post_login_intermediate_failure(failure_context):
        hints.append(
            "The application is waiting for an explicit post-login destination choice. Remove any pre-choice login-URL gate, "
            "restore the explicit destination, and only then replay the failed business action or verify business content."
        )
    if _menu_helper_failed_for_visible_business_item(failure_context):
        hints.append("A visible business label exists but the helper may be looking for the wrong role. Use text-first clicking or a local wrapper for the generated spec.")
    if search_result_selection_stalled(failure_context):
        hints.append(
            "The query and named result are visible, but the result was not selected. Use searchAndSelectResult and remove downstream assertions that run before verified navigation/content change."
        )
    if "expect(locator).tobevisible" in text or "to be visible" in text:
        hints.append("A visibility assertion failed. Prefer waiting for the next user-requested business state over cosmetic or transient page text.")
    detail_evidence = detail_presentation_evidence(failure_context)
    if detail_evidence.mismatch:
        hints.append(
            "Runner evidence proves the detail view is already open as a full page or selected tab/tabpanel. "
            "Replace modal-only detection with expectPageOrPanelContains(page, [...]). If the flow must leave details, "
            "use returnFromDetail(page, ...) rather than closeModal/expectModalClosed alone."
        )
    if "strict mode violation" in text:
        hints.append(
            "The locator matched multiple elements. Narrow it with typed controls, scope, role, exact accessible name, or the target business row; never select first/last/nth to hide ambiguity."
        )
    return list(dict.fromkeys(hints))


def _helper_contract_reference() -> str:
    return "\n".join(
        [
            "- `ensureExecutionContext(page, ...)` restores supported runtime authentication, selects only an explicit Planner/DSL destination confirmed by current evidence, and replays a safe navigation prefix only after state recovery or when its first step is visibly available on the current recovery root. On a deep activePage route, repair the failed current-page action instead of restarting earlier navigation.",
            "- `loginWithFields(page, ...)` is useful for normal login pages, but if the Runner stack trace fails inside this helper while the snapshot already shows a post-login UI, the repaired spec should bypass or wrap it locally.",
            "- `expandSidebarGroup` and `clickSidebarItem` resolve exact visible menu semantics inside sidebar scope and emit candidate diagnostics. Repair their DSL/helper parameters before using a local fallback.",
            "- `clickTableRowAction` is preferred for row actions. Use an exact business-key RowMatch with valueFromContext for dynamic orders and actionSemantic/acceptedActionNames for aliases inside the unique logical row.",
            "- `expectModalOpen` is preferred for dialogs/drawers, but the repaired spec may add business-text assertions inside the modal after it opens.",
            "- `closeModal` and `expectModalClosed` are preferred when the requirement asks to close an opened dialog/drawer and verify it disappeared.",
            "- `expectPageOrPanelContains(page, [...])` is preferred after clicking details/view actions when the target content may open as a page, tab, dialog, or drawer.",
            "- `takeEvidenceScreenshot` should remain for requested or useful evidence points.",
            "- `dismissObstructiveOverlays(page)` closes common assistant/customer-service/guide overlays. Use it before interactions if evidence shows a floating helper or popup blocks the page.",
            "- `clickTextAndMaybeSwitchPage(page, text, { scopeText, allowAny })` clicks a visible text/button/link and returns the newly opened page when the click opens a tab/window. Duplicate names remain an ambiguity error by default. For repeated-list actions, allowAny:true requires a unique observed semantic scopeText and explicit immutable requirement/Planner authorization to choose any one matching item; never introduce it merely to hide ambiguity.",
            "- `searchAndSelectResult(page, { label, value, resultText })` fills a stable search field, ranks real clickable same-name results, clicks candidates, and refuses to continue until page/tab/content state changes.",
            "- `captureOrderNumber`, `createRunContext`, and `requireRunContextValue` carry createdOrderNumber across pages; missing context must fail explicitly and must never be replaced with a guessed literal.",
        ]
    )


def _targeted_repair_warnings(code: str, failure_context: str) -> list[str]:
    warnings: list[str] = []
    if (
        post_login_intermediate_failure(failure_context)
        and code_has_login_exit_assertion(code)
        and not _code_selects_visible_choice_before_login_url_gate(code, failure_context)
    ):
        warnings.append(
            "Runner evidence shows an authenticated post-login chooser, but the repaired spec still "
            "requires the URL to leave /login before selecting it. Add the missing destination click before any URL assertion."
        )
    if _login_helper_blocked_after_chooser_visible(failure_context) and re.search(r"\bloginWithFields\s*\(", code):
        warnings.append(
            "The failure evidence shows a structurally proven post-login chooser while `loginWithFields` was still waiting. "
            "The repaired spec still calls `loginWithFields`; replace it with a test-local login routine or wrapper "
            "that treats the chooser as the next authenticated state."
        )
    if _menu_helper_failed_for_visible_business_item(failure_context) and re.search(r"\bclickMenuItem\s*\(", code):
        warnings.append(
            "The failure evidence shows a visible business menu/card item that the generic menu helper could not click. "
            "Add a local text/card click fallback or replace the fragile `clickMenuItem` call for that target."
        )
    if search_result_selection_stalled(failure_context) and not re.search(r"\bsearchAndSelectResult\s*\(", code):
        warnings.append(
            "Runner evidence shows the named search result remained visible and unselected. The repaired spec must use "
            "searchAndSelectResult or an equivalent explicit result click with verified state change; assertion-only edits are rejected."
        )
    detail_evidence = detail_presentation_evidence(failure_context)
    if detail_evidence.mismatch and code_uses_modal_only_detail_oracle(code):
        warnings.append(
            "The Runner snapshot proves detail content is open on a full page or selected tab, but the repaired spec "
            "still accepts only modal/drawer containers. Use expectPageOrPanelContains for stable detail business text."
        )
    if (
        detail_evidence.mismatch
        and re.search(r"\b(?:closeDetailsWindow|closeModal|expectModalClosed)\s*\(", code)
        and not re.search(r"\breturnFromDetail\s*\(", code)
    ):
        warnings.append(
            "The repaired detail-close path is still modal-only. Use returnFromDetail for page/tab/modal/drawer/new-page flows."
        )
    if (
        "rejected a blocker-only captcha/mfa observation" in failure_context.lower()
        and CAPTCHA_MFA_BLOCKER_PATTERN.search(code)
    ):
        warnings.append(
            "Fixed runtime security values are available, but the repaired spec still returns a captcha_mfa blocker. "
            "Use the configured runtime fields to perform login and continue the requested business flow."
        )
    return warnings


def _validate_healer_code(
    code: str,
    failure_context: str,
    *,
    business_context: str = "",
) -> str | None:
    validation_error = validate_generated_code_for_runner(
        code,
        check_runtime_env=False,
        business_context=business_context,
    )
    if validation_error:
        return validation_error

    warnings = _targeted_repair_warnings(code, failure_context)
    if warnings:
        return "Healer output did not address the Runner evidence: " + " ".join(warnings)

    syntax_error = validate_generated_code_syntax_for_runner(
        code,
        business_context=business_context,
    )
    if syntax_error:
        return syntax_error

    return None


def _select_valid_code_block(
    text: str,
    failure_context: str,
    *,
    business_context: str = "",
) -> tuple[str, str | None]:
    blocks = _extract_code_blocks(text)
    if not blocks:
        return "", "Healer output did not contain a fenced TypeScript/JavaScript code block."

    first_error = ""
    for block in blocks:
        validation_error = _validate_healer_code(
            block,
            failure_context,
            business_context=business_context,
        )
        if not validation_error:
            return block, None
        if not first_error:
            first_error = validation_error

    return blocks[0], first_error or "Healer output did not contain a valid executable Playwright Test spec."


def _normalized_candidate_hash(code: str) -> str:
    normalized = re.sub(r"\s+", " ", code or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _candidate_progress_error(
    candidate: str,
    *,
    original_code: str,
    healing_input: HealingInput | None,
    prior_proposals: list[str],
    require_behavior_delta: bool,
) -> str | None:
    """Reject no-op/equivalent proposals before they escape the Healer call.

    The service boundary still performs the authoritative structured Patch
    gate.  This earlier check exists so a rejected proposal can be fed back to
    the same Healer invocation and escalated instead of ending recovery.
    """

    if not candidate.strip():
        return "NO_EXECUTABLE_PROPOSAL: the proposal contains no complete executable candidate."
    candidate_hash = _normalized_candidate_hash(candidate)
    if candidate_hash == _normalized_candidate_hash(original_code):
        return "NO_EXECUTABLE_DELTA: the proposal is equivalent to the currently failing candidate."
    if candidate_hash in {_normalized_candidate_hash(value) for value in prior_proposals if value.strip()}:
        return "REPEATED_PROPOSAL: the same candidate was already rejected during this Healer invocation."

    if healing_input is not None:
        code_location = re.sub(
            r":\d+(?::\d+)?$",
            "",
            healing_input.generated_artifacts.code_location,
        ) or "generated.spec.ts"
        local_patch = build_local_ts_patch(
            original_code,
            candidate,
            failure_fingerprint=healing_input.failure.fingerprint,
            file=code_location,
            reason="Healer proposal progress check.",
        )
        if local_patch is not None:
            proposal_patch_fingerprint = healing_patch_fingerprint([local_patch])
            failed_patch_fingerprints = {
                attempt.patch_fingerprint or healing_patch_fingerprint(attempt.patches)
                for attempt in healing_input.repair_history
                if attempt.runner_success is False and attempt.patches
            }
            if proposal_patch_fingerprint and proposal_patch_fingerprint in failed_patch_fingerprints:
                return (
                    "EQUIVALENT_FAILED_PATCH: the structured proposal is equivalent to a repair "
                    "that already failed Runner."
                )

    if require_behavior_delta:
        candidate_behavior = recovery_behavior_fingerprint(candidate)
        failed_behaviors = {
            recovery_behavior_fingerprint(value)
            for value in [original_code, *prior_proposals]
            if value.strip()
        }
        if candidate_behavior in failed_behaviors:
            return (
                "NO_BEHAVIOR_DELTA: this interaction failure requires a changed executable action, "
                "scope, helper arguments, or page-transition strategy; assertion-only edits are not a repair."
            )
    return None


def _render_action_dsl_candidate(
    task: TestTask,
    action_dsl: str,
    *,
    failure_context: str = "",
    planner_context: str = "",
) -> tuple[str, str | None]:
    if not action_dsl.strip():
        return "", "No Action DSL was available to rebuild deterministic generated code."

    try:
        action_plan = parse_action_plan_json(action_dsl)
    except ValueError as exc:
        return "", f"Action DSL could not be parsed for deterministic rebuild: {exc}"

    if detail_presentation_evidence(failure_context).mismatch:
        action_plan, _ = normalize_detail_presentation_actions(
            action_plan,
            plan_text=planner_context,
            evidence_context=failure_context,
            force_shape_agnostic=True,
        )

    code = render_playwright_test(task, action_plan, planner_context=planner_context)
    validation_error = validate_generated_code_for_runner(
        code,
        check_runtime_env=False,
        business_context=f"{task.instruction}\n{action_dsl}",
    )
    if validation_error:
        return "", validation_error

    syntax_error = validate_generated_code_syntax_for_runner(
        code,
        business_context=f"{task.instruction}\n{action_dsl}",
    )
    if syntax_error:
        return "", syntax_error

    return code, None


FRAME_AWARE_LOGIN_HELPER = r"""
type LocalLoginOptions = {
  username?: string;
  password?: string;
  captcha?: string;
};

const LOCAL_LOGIN_TEXT_PATTERN = /^(login|sign in|log in|\u767b\s*\u5f55|\u767b\u5f55|\u767b\u9646)$/i;
const LOCAL_USERNAME_PATTERN =
  /username|user|account|email|mail|phone|mobile|\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u624b\u673a\u53f7/i;
const LOCAL_PASSWORD_PATTERN = /password|passwd|pwd|\u5bc6\u7801/i;
const LOCAL_CAPTCHA_PATTERN = /captcha|verification|verify|code|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801/i;

async function loginWithFieldsAcrossFrames(page: Page, options: LocalLoginOptions): Promise<void> {
  await fillFirstVisibleAcrossFrames(
    () => localUsernameCandidates(page),
    options.username ?? '',
    'username/account field',
  );
  await fillFirstVisibleAcrossFrames(
    () => localPasswordCandidates(page),
    options.password ?? '',
    'password field',
  );

  if (options.captcha !== undefined) {
    const captcha = await optionalFirstVisibleAcrossFrames(() => localCaptchaCandidates(page));
    if (captcha) {
      await expect(captcha).toBeEditable();
      await captcha.fill(options.captcha);
    }
  }

  const loginButton = await firstVisibleAcrossFrames(() => localLoginButtonCandidates(page), 'login button');
  await expect(loginButton).toBeEnabled({ timeout: 30000 });
  await loginButton.click({ timeout: 30000 });
  await page.waitForLoadState('domcontentloaded').catch(() => undefined);
  await page.waitForTimeout(1000);
}

async function fillFirstVisibleAcrossFrames(
  candidates: () => Locator[],
  value: string,
  description: string,
): Promise<void> {
  const field = await firstVisibleAcrossFrames(candidates, description);
  await expect(field).toBeEditable({ timeout: 30000 });
  await field.fill(value);
}

async function firstVisibleAcrossFrames(
  candidates: () => Locator[],
  description: string,
  timeout = 30000,
): Promise<Locator> {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    for (const locator of candidates()) {
      const count = await locator.count().catch(() => 0);
      for (let index = 0; index < count; index += 1) {
        const candidate = locator.nth(index);
        if (await candidate.isVisible().catch(() => false)) {
          return candidate;
        }
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Could not find visible element within ${timeout}ms: ${description}`);
}

async function optionalFirstVisibleAcrossFrames(candidates: () => Locator[]): Promise<Locator | null> {
  for (const locator of candidates()) {
    const count = await locator.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      const candidate = locator.nth(index);
      if (await candidate.isVisible().catch(() => false)) {
        return candidate;
      }
    }
  }
  return null;
}

function localLoginScopes(page: Page): Array<Page | Frame> {
  return [page, ...page.frames()];
}

function localUsernameCandidates(page: Page): Locator[] {
  return localLoginScopes(page).flatMap((scope) => [
    scope.getByLabel(LOCAL_USERNAME_PATTERN),
    scope.getByPlaceholder(LOCAL_USERNAME_PATTERN),
    scope.locator('input[type="text"], input:not([type]), input[type="email"], input[type="tel"]'),
  ]);
}

function localPasswordCandidates(page: Page): Locator[] {
  return localLoginScopes(page).flatMap((scope) => [
    scope.getByLabel(LOCAL_PASSWORD_PATTERN),
    scope.getByPlaceholder(LOCAL_PASSWORD_PATTERN),
    scope.locator('input[type="password"]'),
  ]);
}

function localCaptchaCandidates(page: Page): Locator[] {
  return localLoginScopes(page).flatMap((scope) => [
    scope.getByLabel(LOCAL_CAPTCHA_PATTERN),
    scope.getByPlaceholder(LOCAL_CAPTCHA_PATTERN),
    scope.locator('input[name*="captcha" i], input[name*="code" i]'),
  ]);
}

function localLoginButtonCandidates(page: Page): Locator[] {
  return localLoginScopes(page).flatMap((scope) => [
    scope.getByRole('button', { name: LOCAL_LOGIN_TEXT_PATTERN }),
    scope.getByRole('link', { name: LOCAL_LOGIN_TEXT_PATTERN }),
    scope.getByText(LOCAL_LOGIN_TEXT_PATTERN),
  ]);
}
""".strip()


def _repair_redacted_credential_expressions(code: str) -> str:
    repaired = code
    repaired = re.sub(
        r"\busername\s*=\s*<redacted>\s*\|\|\s*''",
        "username: process.env.TEST_USERNAME || ''",
        repaired,
    )
    repaired = re.sub(
        r"\bpassword\s*=\s*<redacted>\s*\|\|\s*''",
        "password: process.env.TEST_PASSWORD || ''",
        repaired,
    )
    repaired = re.sub(
        r"\busername\s*:\s*<redacted>(?:\s*\|\|\s*'')?",
        "username: process.env.TEST_USERNAME || ''",
        repaired,
    )
    repaired = re.sub(
        r"\bpassword\s*:\s*<redacted>(?:\s*\|\|\s*'')?",
        "password: process.env.TEST_PASSWORD || ''",
        repaired,
    )
    return repaired


def _needs_frame_aware_login_repair(failure_context: str, code: str) -> bool:
    text = failure_context.lower()
    return (
        "username/account" in text
        and "could not find visible element" in text
        and re.search(r"\bloginWithFields\s*\(", code) is not None
    )


def _ensure_playwright_type_imports(code: str) -> str:
    pattern = re.compile(
        r"import\s+\{\s*(?P<names>[^}]+?)\s*\}\s+from\s+(['\"])@playwright/test\2;",
        flags=re.S,
    )
    match = pattern.search(code)
    if not match:
        return code

    names = [part.strip() for part in match.group("names").replace("\n", " ").split(",")]
    names = [name for name in names if name]
    for required in ("type Frame", "type Locator", "type Page"):
        if required not in names:
            names.append(required)
    replacement = "import { " + ", ".join(names) + " } from '@playwright/test';"
    return code[: match.start()] + replacement + code[match.end() :]


def _replace_login_with_frame_aware_login(code: str) -> tuple[str, bool]:
    pattern = re.compile(
        r"await\s+loginWithFields\s*\(\s*(?P<page>[^,]+?)\s*,\s*\{(?P<options>.*?)\}\s*\);",
        flags=re.S,
    )

    def replace(match: re.Match[str]) -> str:
        return f"await loginWithFieldsAcrossFrames({match.group('page').strip()}, {{{match.group('options')}}});"

    repaired, count = pattern.subn(replace, code, count=1)
    return repaired, count > 0


def _insert_frame_aware_login_helper(code: str) -> str:
    if "function loginWithFieldsAcrossFrames" in code:
        return code

    match = re.search(r"\ntest\s*\(", code)
    if not match:
        return code
    return code[: match.start()] + "\n\n" + FRAME_AWARE_LOGIN_HELPER + "\n" + code[match.start() :]


def _deterministic_healer_fallback(
    *,
    task: TestTask,
    action_dsl: str,
    generated_code: str,
    failure_context: str,
    planner_context: str = "",
) -> tuple[str, str, str, str | None]:
    base_code = _repair_redacted_credential_expressions(generated_code)
    should_rebuild_from_dsl = bool(
        validate_generated_code_for_runner(base_code, check_runtime_env=False)
        or detail_presentation_evidence(failure_context).mismatch
    )
    if should_rebuild_from_dsl:
        rebuilt_code, _ = _render_action_dsl_candidate(
            task,
            action_dsl,
            failure_context=failure_context,
            planner_context=planner_context,
        )
        if rebuilt_code:
            base_code = rebuilt_code

    repaired = base_code
    change_summary = ""
    if _needs_frame_aware_login_repair(failure_context, repaired):
        repaired = _ensure_playwright_type_imports(repaired)
        repaired, changed = _replace_login_with_frame_aware_login(repaired)
        if changed:
            repaired = _insert_frame_aware_login_helper(repaired)
            change_summary = (
                "Replaced the generic login helper call with a test-local frame-aware login routine while preserving "
                "the generated helper-based spec imports. Runner must be rerun for the final PASS/FAIL."
            )

    if not change_summary:
        change_summary = (
            "Returned the best available helper-based generated spec because model repair attempts did not produce "
            "a complete executable Playwright Test file. Runner must be rerun for the final PASS/FAIL."
        )

    validation_error = _validate_healer_code(
        repaired,
        failure_context,
        business_context=f"{task.instruction}\n{action_dsl}",
    )
    if validation_error and _needs_frame_aware_login_repair(failure_context, repaired):
        validation_error = validate_generated_code_for_runner(
            repaired,
            check_runtime_env=False,
            business_context=f"{task.instruction}\n{action_dsl}",
        ) or validate_generated_code_syntax_for_runner(
            repaired,
            business_context=f"{task.instruction}\n{action_dsl}",
        )
    if validation_error:
        return "", "", change_summary, validation_error

    diagnosis = (
        "The model repair attempts did not return a valid Playwright Test spec. "
        "Healer used a deterministic fallback based on the existing helper-based generated spec."
    )
    return repaired, diagnosis, change_summary, None


def _build_healer_context_result(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    progress_hints: list[str] | None = None,
) -> ContextBudgetResult:
    return build_healer_context(
        task=task,
        approved_plan=approved_plan,
        action_dsl=action_dsl,
        generated_code=generated_code,
        failure_context=(
            failure_context.strip()
            or "No runtime failure log was provided. Perform a preflight hardening review."
        ),
        helper_contract=_helper_contract_reference(),
        repair_hints=[*_build_repair_hints(failure_context), *(progress_hints or [])],
    )


def _build_healer_message(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    progress_hints: list[str] | None = None,
) -> str:
    return _build_healer_context_result(
        task=task,
        approved_plan=approved_plan,
        action_dsl=action_dsl,
        generated_code=generated_code,
        failure_context=failure_context,
        progress_hints=progress_hints,
    ).rendered


def _build_healer_retry_message(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    previous_output: str,
    validation_error: str,
    attempt_number: int,
    minimum_repair_layer: str = "dsl_parameters",
    progress_hints: list[str] | None = None,
) -> str:
    return "\n".join(
        [
            _build_healer_message(
                task=task,
                approved_plan=approved_plan,
                action_dsl=action_dsl,
                generated_code=generated_code,
                failure_context=failure_context,
                progress_hints=progress_hints,
            ),
            "",
            f"The previous Healer proposal #{attempt_number} was rejected before Runner.",
            f"Escalate the proposal to at least repair layer `{minimum_repair_layer}`.",
            "Return a genuinely different executable strategy: Diagnosis, one complete fenced TypeScript spec, and Fix summary.",
            "Do not repeat the rejected code, its patch, or behavior-equivalent assertion/timeout changes.",
            "",
            "Proposal rejection evidence:",
            validation_error,
            "",
            "Previous Healer output:",
            compact_previous_output(previous_output),
        ]
    )


async def heal_generated_test(
    *,
    task: TestTask,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    provider_id: str,
    model_name: str,
    healing_input: HealingInput | dict[str, object] | None = None,
) -> HealerRunResult:
    from .graph import _create_model, _message_text

    input_model = (
        healing_input
        if isinstance(healing_input, HealingInput)
        else HealingInput.model_validate(healing_input)
        if healing_input
        else None
    )
    repair_progress = repair_progress_from_history(input_model)
    progress_hints = repair_progress_hints(repair_progress)
    if input_model is not None:
        failure_context = "\n\n".join(
            [
                failure_context,
                "P0-Final HealingInput (immutable requirement, activePage evidence, re-exploration, and repair history):",
                json.dumps(
                    healing_input_dict(input_model),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                ),
            ]
        )

    healer_business_context = "\n".join(
        value for value in (task.instruction, approved_plan, action_dsl) if value.strip()
    )

    if not generated_code.strip():
        return HealerRunResult(
            success=False,
            error="Healer requires generated Playwright test code.",
            steps=["Healer skipped because generated code is empty."],
        )

    steps = ["Healer reviewed the generated test code and Runner/human failure context."]
    generated_code_error = validate_generated_code_for_runner(
        generated_code,
        check_runtime_env=False,
        business_context=healer_business_context,
    )
    if not generated_code_error:
        generated_code_error = validate_generated_code_syntax_for_runner(
            generated_code,
            business_context=healer_business_context,
        )
    original_candidate_was_executable = not generated_code_error
    if generated_code_error:
        if repair_layer_allowed(repair_progress, "dsl_parameters"):
            rebuilt_code, rebuild_error = _render_action_dsl_candidate(
                task,
                action_dsl,
                failure_context=failure_context,
                planner_context=approved_plan,
            )
            if rebuilt_code:
                return HealerRunResult(
                    success=True,
                    summary="Healer rebuilt a complete deterministic Playwright Test spec from the validated Action DSL. Rerun Runner for the final PASS/FAIL.",
                    diagnosis=redact_sensitive_text(
                        "Runner rejected the current generated code before execution: "
                        f"{generated_code_error}"
                    ),
                    change_summary=(
                        "Re-rendered the validated Action DSL through the deterministic Playwright Test renderer "
                        "so the output imports @playwright/test, imports '../helpers', and contains a complete test(...). "
                        "Runner must be rerun for the final PASS/FAIL."
                    ),
                    healed_code=rebuilt_code,
                    healed_action_dsl=action_dsl,
                    repair_layer="dsl_parameters",
                    raw_output="",
                    steps=[
                        *steps,
                        f"Existing generated code failed Runner preflight: {generated_code_error}",
                        "Healer rebuilt the spec from the validated Action DSL instead of asking the model to hand-write TypeScript.",
                        "Healer output passed executable-code validation and Playwright discovery preflight.",
                        "Healer output must be sent back through Runner before it is considered a real test result.",
                    ],
                    error=None,
                )

            steps.append(f"Existing generated code failed Runner preflight: {generated_code_error}")
            steps.append(f"Action DSL rebuild was unavailable: {rebuild_error}")
        else:
            steps.append(
                "Healer skipped the deterministic DSL rebuild because that layer already reproduced the latest Runner failure."
            )

    repair_strategy = select_repair_strategy(failure_context)
    effective_failure_type = (
        input_model.failure.type if input_model is not None else repair_strategy.failure_type
    )
    steps.append(
        "Healer repair priority: "
        + " -> ".join(repair_strategy.layers)
        + f" (failure type: {effective_failure_type})."
    )
    steps.extend(progress_hints)
    if effective_failure_type in {
        "PORTAL_SELECTION_REQUIRED",
        "AUTH_STATE_NOT_READY",
        "NAVIGATION_NOT_COMPLETED",
        "PRECONDITION_NOT_MET",
    } and action_dsl.strip() and repair_layer_allowed(repair_progress, "dsl_parameters"):
        guarded_code, guarded_render_error = _render_action_dsl_candidate(
            task,
            action_dsl,
            failure_context=failure_context,
            planner_context=approved_plan,
        )
        guarded_validation_error = guarded_render_error
        if guarded_code and not guarded_validation_error:
            guarded_validation_error = _validate_healer_code(
                guarded_code,
                failure_context,
                business_context=healer_business_context,
            )
        if (
            guarded_code
            and not guarded_validation_error
            and "ensureExecutionContext" in guarded_code
            and guarded_code.strip() != generated_code.strip()
        ):
            return HealerRunResult(
                success=True,
                summary=(
                    "Healer restored the execution-context guard from the validated Action DSL. "
                    "Rerun Runner to restore the evidence-backed execution context and replay the failed action."
                ),
                diagnosis=redact_sensitive_text(
                    f"Runner classified the active page state as {effective_failure_type}; the business helper failed before its execution precondition was ready."
                ),
                change_summary=(
                    "Re-rendered the unchanged business Action DSL with ensureExecutionContext before business actions. "
                    "The guard uses supported runtime credentials, selects only an explicit Planner/DSL destination confirmed by evidence, "
                    "replays only safe navigation, and keeps the original failed action unchanged."
                ),
                healed_code=guarded_code,
                healed_action_dsl=action_dsl,
                repair_layer="dsl_parameters",
                raw_output="",
                steps=[
                    *steps,
                    "Healer preserved the approved Action DSL and immutable business target.",
                    "Healer re-rendered the spec through the deterministic execution-context guard instead of weakening the failed locator.",
                    "Runner must rerun the complete spec; that rerun restores the precondition and naturally replays the original failed action.",
                ],
                error=None,
            )
        if guarded_validation_error:
            steps.append(
                "Execution-context deterministic rebuild was unavailable: "
                + str(guarded_validation_error)
            )
    if action_dsl.strip():
        try:
            parsed_action_plan = parse_action_plan_json(action_dsl)
        except ValueError as exc:
            steps.append(f"Healer could not parse Action DSL for layered repair: {exc}")
        else:
            repaired_action_plan, _, dsl_changes, structured_patches = repair_action_plan_with_patches(
                parsed_action_plan,
                failure_context,
                failure_fingerprint=input_model.failure.fingerprint if input_model else "",
                action_index=(
                    input_model.planner_context.failed_step_index
                    if input_model and input_model.planner_context.failed_step_index >= 0
                    else None
                ),
                healing_input=input_model,
            )
            if dsl_changes:
                proposed_dsl_layer = repair_layer_for_patches(structured_patches)
                proposed_patch_fingerprint = healing_patch_fingerprint(structured_patches)
                if not repair_layer_allowed(repair_progress, proposed_dsl_layer):
                    steps.append(
                        f"Healer skipped an equivalent `{proposed_dsl_layer}` repair because the latest Runner history requires at least `{repair_progress.minimum_layer}`."
                    )
                    dsl_changes = []
                elif (
                    proposed_patch_fingerprint
                    and proposed_patch_fingerprint in repair_progress.failed_patch_fingerprints
                ):
                    steps.append(
                        "Healer rejected the deterministic DSL/helper proposal because its structured Patch already failed Runner."
                    )
                    dsl_changes = []
            if dsl_changes:
                healed_action_dsl = action_plan_to_json(repaired_action_plan)
                layered_code, layered_render_error = _render_action_dsl_candidate(
                    task,
                    healed_action_dsl,
                    failure_context=failure_context,
                    planner_context=approved_plan,
                )
                layered_validation_error = (
                    layered_render_error
                    or _validate_healer_code(
                        layered_code,
                        failure_context,
                        business_context=healer_business_context,
                    )
                )
                if layered_code and not layered_validation_error:
                    return HealerRunResult(
                        success=True,
                        summary="Healer repaired Action DSL/helper parameters and rendered a complete Playwright spec. Rerun Runner for final PASS/FAIL.",
                        diagnosis=redact_sensitive_text(
                            f"Runner classified the failure as {repair_strategy.failure_type}; the first safe repair layer was Action DSL/helper parameters."
                        ),
                        change_summary=redact_sensitive_text(
                            " ".join(dsl_changes)
                            + " Runner must rerun the repaired DSL-rendered spec for final PASS/FAIL."
                        ),
                        healed_code=layered_code,
                        healed_action_dsl=healed_action_dsl,
                        repair_layer=proposed_dsl_layer,
                        patches=structured_patches,
                        steps=[
                            *steps,
                            *[f"Healer DSL repair: {change}" for change in dsl_changes],
                            "Healer rendered the repaired DSL through existing deterministic helpers; no TS rewrite was used.",
                        ],
                    )
                steps.append(
                    "Layered DSL repair was available but failed executable-code validation: "
                    + str(layered_validation_error)
                )

    choice_repaired_code, intended_choice = ("", "")
    if repair_layer_allowed(repair_progress, "local_typescript"):
        choice_repaired_code, intended_choice = _repair_post_login_intermediate_code(
            task=task,
            approved_plan=approved_plan,
            action_dsl=action_dsl,
            generated_code=generated_code,
            failure_context=failure_context,
        )
    if intended_choice:
        choice_validation_error = _validate_healer_code(
            choice_repaired_code,
            failure_context,
            business_context=healer_business_context,
        )
        if not choice_validation_error:
            choice_validation_error = _candidate_progress_error(
                choice_repaired_code,
                original_code=generated_code,
                healing_input=input_model,
                prior_proposals=[],
                require_behavior_delta=(
                    original_candidate_was_executable
                    and failure_requires_behavior_delta(effective_failure_type)
                ),
            )
        if not choice_validation_error:
            return HealerRunResult(
                success=True,
                summary=(
                    "Healer inserted the missing post-login destination selection before the login-URL gate. "
                    "Rerun Runner for the final PASS/FAIL."
                ),
                diagnosis=redact_sensitive_text(
                    "Runner evidence showed a valid authenticated choice screen while the URL still contained /login; "
                    "the generated spec asserted URL change before selecting the intended visible destination."
                ),
                change_summary=redact_sensitive_text(
                    f"Inserted an evidence-backed click for {intended_choice!r} before the login URL assertion. "
                    "The choice was accepted only because it appeared in both the test intent/Action DSL and the Runner snapshot."
                ),
                healed_code=choice_repaired_code,
                repair_layer="local_typescript",
                raw_output="",
                steps=[
                    *steps,
                    "Healer classified the unchanged login URL plus visible choice surface as a post-login intermediate state.",
                    f"Healer selected the intended visible destination from intersected plan/DSL and Runner evidence: {intended_choice}.",
                    "Healer added a real interaction before the URL assertion; assertion-only and timeout-only edits were rejected.",
                    "Healer output passed executable-code validation and Playwright discovery preflight.",
                    "Healer output must be sent back through Runner before it is considered a real test result.",
                ],
                error=None,
            )
        steps.append(
            "Deterministic post-login destination repair was rejected before Runner: "
            f"{choice_validation_error}"
        )

    model = _create_model(provider_id, model_name)
    healer_context = _build_healer_context_result(
        task=task,
        approved_plan=approved_plan,
        action_dsl=action_dsl,
        generated_code=generated_code,
        failure_context=failure_context,
        progress_hints=progress_hints,
    )
    steps.append(context_budget_step("Healer prompt", healer_context))
    messages = [
        SystemMessage(content=HEALER_SYSTEM_PROMPT),
        HumanMessage(content=healer_context.rendered),
    ]
    raw_outputs: list[str] = []
    final_validation_error = ""
    diagnosis = ""
    change_summary = ""
    healed_code = ""
    prior_proposals: list[str] = []
    proposal_layer = repair_progress.minimum_layer
    accepted_repair_layer = proposal_layer

    for attempt in range(1, MAX_HEALER_REPAIR_ATTEMPTS + 1):
        response = await model.ainvoke(messages)
        model_output = _message_text(response).strip()
        raw_outputs.append(redact_sensitive_text(model_output))
        healed_code, final_validation_error = _select_valid_code_block(
            model_output,
            failure_context,
            business_context=healer_business_context,
        )
        diagnosis, change_summary = _extract_healer_summary_parts(model_output)
        if not final_validation_error:
            final_validation_error = _candidate_progress_error(
                healed_code,
                original_code=generated_code,
                healing_input=input_model,
                prior_proposals=prior_proposals,
                require_behavior_delta=(
                    original_candidate_was_executable
                    and failure_requires_behavior_delta(effective_failure_type)
                ),
            ) or ""
        if not final_validation_error:
            accepted_repair_layer = proposal_layer
            steps.append(
                f"Healer proposal {attempt} produced a distinct executable `{accepted_repair_layer}` candidate; Playwright discovery preflight reported no error."
            )
            break

        if healed_code.strip():
            prior_proposals.append(healed_code)
        rejected_layer = proposal_layer
        proposal_layer = next_repair_layer(proposal_layer)
        steps.append(
            f"Healer proposal {attempt} at `{rejected_layer}` was rejected before Runner: {final_validation_error}"
        )
        if attempt == MAX_HEALER_REPAIR_ATTEMPTS:
            break

        messages = [
            SystemMessage(content=HEALER_SYSTEM_PROMPT),
            HumanMessage(
                content=_build_healer_retry_message(
                    task=task,
                    approved_plan=approved_plan,
                    action_dsl=action_dsl,
                    generated_code=generated_code,
                    failure_context=failure_context,
                    previous_output=model_output,
                    validation_error=final_validation_error,
                    attempt_number=attempt,
                    minimum_repair_layer=proposal_layer,
                    progress_hints=[
                        *progress_hints,
                        f"Proposal rejection: `{rejected_layer}` was rejected before Runner; switch to at least `{proposal_layer}` with a different executable delta.",
                    ],
                )
            ),
        ]

    raw_output = "\n\n--- Healer attempt ---\n\n".join(raw_outputs)
    if final_validation_error:
        if repair_layer_allowed(repair_progress, "local_typescript"):
            fallback_code, fallback_diagnosis, fallback_change_summary, fallback_error = _deterministic_healer_fallback(
                task=task,
                action_dsl=action_dsl,
                generated_code=generated_code,
                failure_context=failure_context,
                planner_context=approved_plan,
            )
        else:
            fallback_code, fallback_diagnosis, fallback_change_summary, fallback_error = (
                "",
                "",
                "",
                f"Repair history requires at least `{repair_progress.minimum_layer}`; a repeated local deterministic fallback is not eligible.",
            )
        if fallback_code and not fallback_error:
            fallback_error = _candidate_progress_error(
                fallback_code,
                original_code=generated_code,
                healing_input=input_model,
                prior_proposals=prior_proposals,
                require_behavior_delta=(
                    original_candidate_was_executable
                    and failure_requires_behavior_delta(effective_failure_type)
                ),
            )
        if fallback_code and not fallback_error:
            return HealerRunResult(
                success=True,
                summary=(
                    "Healer produced an executable fallback Playwright Test spec after model repair attempts failed. "
                    "Rerun Runner for the final PASS/FAIL."
                ),
                diagnosis=redact_sensitive_text(fallback_diagnosis),
                change_summary=redact_sensitive_text(fallback_change_summary),
                healed_code=fallback_code,
                repair_layer="local_typescript",
                raw_output=raw_output,
                steps=[
                    *steps,
                    f"Model repair proposals were rejected before Runner: {final_validation_error}",
                    "Healer applied a deterministic fallback to preserve a complete helper-based Playwright Test spec.",
                    "Healer fallback output passed executable-code validation and Playwright discovery preflight.",
                    "Healer output must be sent back through Runner before it is considered a real test result.",
                ],
                error=None,
            )

        return HealerRunResult(
            success=False,
            summary="Healer output was not a complete executable Playwright Test spec.",
            diagnosis=redact_sensitive_text(diagnosis),
            change_summary=redact_sensitive_text(change_summary or fallback_change_summary),
            healed_code="",
            raw_output=raw_output,
            steps=[*steps, "Healer output failed executable-code validation and was not promoted."],
            error=fallback_error or final_validation_error,
        )

    return HealerRunResult(
        success=True,
        summary="Healer repaired the generated Playwright Test code. Rerun Runner for the final PASS/FAIL.",
        diagnosis=redact_sensitive_text(diagnosis),
        change_summary=redact_sensitive_text(change_summary),
        healed_code=healed_code,
        repair_layer=accepted_repair_layer,
        raw_output=raw_output,
        steps=[*steps, "Healer output must be sent back through Runner before it is considered a real test result."],
        error=None,
    )


def finalize_healer_result(
    result: HealerRunResult,
    *,
    healing_input: HealingInput | dict[str, object] | None,
    original_action_dsl: str,
    original_code: str,
    allow_full_spec_regeneration: bool = True,
) -> HealerRunResult:
    """Attach a bounded structured patch and enforce immutable business intent."""

    input_model = (
        healing_input
        if isinstance(healing_input, HealingInput)
        else HealingInput.model_validate(healing_input)
        if healing_input
        else None
    )
    if input_model is None:
        return result

    before_code_hash = hashlib.sha256(original_code.encode("utf-8")).hexdigest() if original_code else ""
    after_code_hash = (
        hashlib.sha256(result.healed_code.encode("utf-8")).hexdigest()
        if result.healed_code
        else ""
    )
    shared_updates = {
        "healing_input": healing_input_dict(input_model),
        "reexploration": input_model.reexploration.model_dump(
            mode="json",
            by_alias=True,
            exclude_none=True,
        ),
        "failure_fingerprint": input_model.failure.fingerprint,
        "before_code_hash": before_code_hash,
        "after_code_hash": after_code_hash,
    }
    if not result.success or not result.healed_code.strip():
        return result.model_copy(update=shared_updates)

    candidate_dsl = result.healed_action_dsl or original_action_dsl
    immutable_error = validate_immutable_expectations(
        input_model,
        candidate_dsl=candidate_dsl,
        candidate_code=result.healed_code,
    )
    if immutable_error:
        return HealerRunResult(
            success=False,
            summary="Healer candidate was rejected because it changed immutable business intent.",
            diagnosis=result.diagnosis,
            change_summary=result.change_summary,
            raw_output=result.raw_output,
            steps=[*result.steps, f"P0-Final immutable expectation guard rejected candidate: {immutable_error}"],
            error=immutable_error,
            immutable_expectations_preserved=False,
            **shared_updates,
        )

    if (
        input_model.failure.type in {"LOCATOR_AMBIGUOUS", "LOCATOR_WRONG_CANDIDATE"}
        and result.healed_code.count(".first()") > original_code.count(".first()")
    ):
        return HealerRunResult(
            success=False,
            summary="Healer candidate was rejected because it masked ambiguity with .first().",
            diagnosis=result.diagnosis,
            change_summary=result.change_summary,
            raw_output=result.raw_output,
            steps=[*result.steps, "P0-Final ambiguity guard rejected a newly added positional shortcut."],
            error="A locator ambiguity cannot be repaired by adding .first().",
            **shared_updates,
        )

    patches: list[HealingPatch] = list(result.patches)
    if not patches:
        try:
            original_payload = json.loads(original_action_dsl) if original_action_dsl.strip() else {}
            candidate_payload = json.loads(candidate_dsl) if candidate_dsl.strip() else {}
        except json.JSONDecodeError:
            original_payload, candidate_payload = {}, {}
        original_steps = original_payload.get("steps") if isinstance(original_payload, dict) else []
        candidate_steps = candidate_payload.get("steps") if isinstance(candidate_payload, dict) else []
        changed_indexes: list[int] = []
        if isinstance(original_steps, list) and isinstance(candidate_steps, list) and len(original_steps) == len(candidate_steps):
            changed_indexes = [
                index
                for index, (before, after) in enumerate(zip(original_steps, candidate_steps))
                if before != after and isinstance(before, dict) and isinstance(after, dict)
            ]
            for index in changed_indexes:
                patches.append(
                    build_structured_action_patch(
                        original_step=original_steps[index],
                        repaired_step=candidate_steps[index],
                        action_index=index,
                        failure_fingerprint=input_model.failure.fingerprint,
                        reason=result.change_summary or result.diagnosis or "Healer repaired the failed DSL action.",
                    )
                )

        if not patches and result.healed_code != original_code:
            local_patch = build_local_ts_patch(
                original_code,
                result.healed_code,
                failure_fingerprint=input_model.failure.fingerprint,
                file=(
                    re.sub(r":\d+(?::\d+)?$", "", input_model.generated_artifacts.code_location)
                    or "generated.spec.ts"
                ),
                reason=result.change_summary or result.diagnosis or "Healer repaired the failed generated step.",
            )
            original_invalid = validate_generated_code_for_runner(
                original_code,
                check_runtime_env=False,
                business_context=(
                    input_model.requirement.raw_text
                    + "\n"
                    + input_model.planner_context.markdown_plan
                ),
            )
            if (
                local_patch
                and local_ts_patch_is_bounded(local_patch, original_code)
                and local_ts_patch_matches_failure(
                    local_patch,
                    input_model.generated_artifacts.code_location,
                )
            ):
                patches.append(local_patch)
            elif original_invalid and candidate_dsl.strip():
                failed_index = input_model.planner_context.failed_step_index
                if failed_index < 0:
                    try:
                        candidate_payload = json.loads(candidate_dsl)
                    except json.JSONDecodeError:
                        candidate_payload = {}
                    candidate_steps = candidate_payload.get("steps") if isinstance(candidate_payload, dict) else []
                    failed_index = 0 if isinstance(candidate_steps, list) and len(candidate_steps) == 1 else -1
                if failed_index < 0:
                    return HealerRunResult(
                        success=False,
                        summary="Healer could not safely map the invalid generated code to one DSL action.",
                        diagnosis=result.diagnosis,
                        change_summary=result.change_summary,
                        raw_output=result.raw_output,
                        steps=[*result.steps, "P0-Final action-boundary guard rejected an unmapped whole-spec regeneration."],
                        error="The failed generated fragment could not be mapped to a single DSL action.",
                        **shared_updates,
                    )
                patches.append(
                    DslPatch(
                        failureFingerprint=input_model.failure.fingerprint,
                        actionIndex=failed_index,
                        changes={"regenerateFromValidatedDsl": True},
                        reason="The original spec failed Runner preflight; Healer deterministically re-rendered the validated DSL.",
                        expectedEffect="Restore a complete executable spec without changing business expectations.",
                    )
                )
            else:
                # A black-box Auto run may replace the complete generated spec
                # when the candidate has already passed static validation and
                # immutable business expectations. Runner remains authoritative:
                # the replacement is never persisted unless the next run passes.
                if local_patch and not allow_full_spec_regeneration:
                    return HealerRunResult(
                        success=False,
                        summary="Healer whole-spec regeneration was rejected by the active Harness policy.",
                        diagnosis=result.diagnosis,
                        change_summary=result.change_summary,
                        raw_output=result.raw_output,
                        steps=[
                            *result.steps,
                            "Harness policy rejected an unbounded whole-spec replacement before Runner execution.",
                        ],
                        error="FULL_SPEC_REGENERATION is disabled for this execution entrypoint.",
                        patch_scope="FULL_SPEC_REGENERATION",
                        **shared_updates,
                    )
                if local_patch:
                    patches.append(
                        local_patch.model_copy(
                            update={
                                "reason": (
                                    result.change_summary
                                    or result.diagnosis
                                    or "Healer regenerated the complete case after a bounded repair was insufficient."
                                )
                            }
                        )
                    )
                else:
                    return HealerRunResult(
                        success=False,
                        summary="Healer did not produce a different executable candidate.",
                        diagnosis=result.diagnosis,
                        change_summary=result.change_summary,
                        raw_output=result.raw_output,
                        steps=[*result.steps, "Whole-spec recovery produced no executable difference."],
                        error="No executable recovery candidate was produced.",
                        **shared_updates,
                    )

    if not patches:
        return HealerRunResult(
            success=False,
            summary="Healer candidate made no structured, executable repair.",
            diagnosis=result.diagnosis,
            change_summary=result.change_summary,
            raw_output=result.raw_output,
            steps=[*result.steps, "P0-Final no-progress guard rejected an equivalent candidate."],
            error="No structured repair patch was produced.",
            **shared_updates,
        )

    failed_index = input_model.planner_context.failed_step_index
    if failed_index < 0 and any(isinstance(patch, (DslPatch, HelperArgsPatch)) for patch in patches):
        try:
            original_payload = json.loads(original_action_dsl) if original_action_dsl.strip() else {}
        except json.JSONDecodeError:
            original_payload = {}
        original_steps = original_payload.get("steps") if isinstance(original_payload, dict) else []
        if isinstance(original_steps, list) and len(original_steps) == 1:
            failed_index = 0
        else:
            return HealerRunResult(
                success=False,
                summary="Healer candidate could not be scoped to one failed DSL action.",
                diagnosis=result.diagnosis,
                change_summary=result.change_summary,
                raw_output=result.raw_output,
                steps=[*result.steps, "P0-Final patch scope guard rejected an unmapped action patch."],
                error="Structured action Patch requires an exact failed action index.",
                **shared_updates,
            )
    unrelated_action_patches = [
        patch
        for patch in patches
        if isinstance(patch, (DslPatch, HelperArgsPatch))
        and failed_index >= 0
        and patch.action_index != failed_index
    ]
    if unrelated_action_patches:
        return HealerRunResult(
            success=False,
            summary="Healer candidate changed DSL actions outside the failed step.",
            diagnosis=result.diagnosis,
            change_summary=result.change_summary,
            raw_output=result.raw_output,
            steps=[*result.steps, "P0-Final patch scope guard rejected unrelated DSL changes."],
            error="Structured DSL patch escaped the failed action boundary.",
            **shared_updates,
        )

    patch_fingerprint = healing_patch_fingerprint(patches)
    previous_patch_fingerprints = {
        attempt.patch_fingerprint or healing_patch_fingerprint(attempt.patches)
        for attempt in input_model.repair_history
        if attempt.patches
    }
    if patch_fingerprint and patch_fingerprint in previous_patch_fingerprints:
        return HealerRunResult(
            success=False,
            summary="Healer stopped because the new structured Patch is equivalent to an earlier failed repair.",
            diagnosis=result.diagnosis,
            change_summary=result.change_summary,
            raw_output=result.raw_output,
            steps=[*result.steps, "P0-Final equivalent-patch guard stopped a no-progress retry."],
            error="Equivalent structured repair Patch already failed in this case-level history.",
            patch_fingerprint=patch_fingerprint,
            **shared_updates,
        )

    patch_scope = "NONE"
    if any(
        isinstance(patch, TsPatch) and not local_ts_patch_is_bounded(patch, original_code)
        for patch in patches
    ):
        patch_scope = "FULL_SPEC_REGENERATION"
    elif any(isinstance(patch, TsPatch) for patch in patches):
        patch_scope = "LOCAL_TS_PATCH"
    elif any(isinstance(patch, HelperArgsPatch) for patch in patches):
        patch_scope = "HELPER_ARGS_PATCH"
    elif any(isinstance(patch, DslPatch) for patch in patches):
        patch_scope = "DSL_PATCH"

    changed_fields = sorted(
        {
            str(field)
            for patch in patches
            if isinstance(patch, (DslPatch, HelperArgsPatch))
            for field in (
                patch.changes.keys()
                if isinstance(patch, DslPatch)
                else patch.replace_args.keys()
            )
        }
    )
    helper_names = sorted(
        {
            patch.helper_name
            for patch in patches
            if isinstance(patch, HelperArgsPatch) and patch.helper_name
        }
    )
    capability_candidate = {
        "failureType": input_model.failure.type,
        "failureStage": input_model.failure.stage,
        "patchScope": patch_scope,
        "changedFields": changed_fields,
        "helperNames": helper_names,
        "repairOwner": "healer",
    }
    return result.model_copy(
        update={
            **shared_updates,
            "patches": patches,
            "patch_fingerprint": patch_fingerprint,
            "patch_scope": patch_scope,
            "capability_candidate": capability_candidate,
            "immutable_expectations_preserved": True,
        }
    )
