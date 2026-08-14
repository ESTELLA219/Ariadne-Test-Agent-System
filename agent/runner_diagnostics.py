"""Structured failure extraction and fallback classification for Runner output."""

from __future__ import annotations

import json
import re
from typing import Iterable

from .post_login_contract import post_login_choice_labels, post_login_choice_prompt_visible
from .schemas import RunnerFailureDiagnostic


STRUCTURED_FAILURE_PREFIX = "AGENT_RUNNER_DIAGNOSTIC:"
ACTIVE_PAGE_CONTEXT_PREFIX = "AGENT_ACTIVE_PAGE_CONTEXT:"


def extract_structured_diagnostics(*texts: str) -> list[RunnerFailureDiagnostic]:
    diagnostics: list[RunnerFailureDiagnostic] = []
    decoder = json.JSONDecoder()
    for text in texts:
        cursor = 0
        while True:
            marker = (text or "").find(STRUCTURED_FAILURE_PREFIX, cursor)
            if marker < 0:
                break
            payload_start = marker + len(STRUCTURED_FAILURE_PREFIX)
            payload = (text or "")[payload_start:].lstrip()
            try:
                value, consumed = decoder.raw_decode(payload)
            except (json.JSONDecodeError, TypeError):
                cursor = payload_start
                continue
            cursor = payload_start + consumed
            if not isinstance(value, dict):
                continue
            try:
                diagnostics.append(RunnerFailureDiagnostic.model_validate(value))
            except Exception:
                continue
    return _deduplicate(diagnostics)


def extract_active_page_contexts(*texts: str) -> list[dict[str, object]]:
    contexts: list[dict[str, object]] = []
    decoder = json.JSONDecoder()
    for text in texts:
        cursor = 0
        while True:
            marker = (text or "").find(ACTIVE_PAGE_CONTEXT_PREFIX, cursor)
            if marker < 0:
                break
            payload_start = marker + len(ACTIVE_PAGE_CONTEXT_PREFIX)
            payload = (text or "")[payload_start:].lstrip()
            try:
                value, consumed = decoder.raw_decode(payload)
            except (json.JSONDecodeError, TypeError):
                cursor = payload_start
                continue
            cursor = payload_start + consumed
            if isinstance(value, dict):
                contexts.append(value)
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for context in contexts:
        key = json.dumps(context, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            result.append(context)
    return result


def classify_runner_failure(*texts: str) -> list[RunnerFailureDiagnostic]:
    """Prefer helper-emitted JSON; otherwise classify the first concrete error."""

    combined = "\n".join(text for text in texts if text).strip()
    structured = extract_structured_diagnostics(*texts)
    active_contexts = extract_active_page_contexts(*texts)
    active_context = active_contexts[-1] if active_contexts else {}
    execution_context = _execution_context_diagnostic(combined, active_context)
    if structured:
        if execution_context:
            already_contextual = any(
                item.failure_type
                in {
                    "PORTAL_SELECTION_REQUIRED",
                    "AUTH_STATE_NOT_READY",
                    "NAVIGATION_NOT_COMPLETED",
                    "PRECONDITION_NOT_MET",
                }
                for item in structured
            )
            generic_downstream = all(
                item.failure_type in {"UNKNOWN", "LOCATOR_NOT_FOUND", "LOCATOR_HIDDEN"}
                for item in structured
            )
            strong_page_state = execution_context.failure_type in {
                "PORTAL_SELECTION_REQUIRED",
                "AUTH_STATE_NOT_READY",
                "NAVIGATION_NOT_COMPLETED",
            }
            if not already_contextual and (strong_page_state or generic_downstream):
                return [execution_context]
        code_location = _generated_code_location(combined)
        source_line = _source_line(combined)
        enriched: list[RunnerFailureDiagnostic] = []
        for item in structured:
            updates: dict[str, str] = {}
            if code_location and not item.code_location:
                updates["code_location"] = code_location
            if source_line and not item.source_line:
                updates["source_line"] = source_line
            if updates:
                item = item.model_copy(update=updates)
            enriched.append(_with_active_page_context(item, active_context))
        return enriched

    if not combined:
        return []
    lower = combined.lower()
    if execution_context:
        return [execution_context]
    strict_mode = _native_strict_mode_diagnostic(combined, active_context)
    if strict_mode:
        return [strict_mode]
    if "g013" in lower or "existing-business-value" in lower or "existing business value" in lower:
        field_match = re.search(
            r"(?:field=|字段[‘'\"“])(?P<field>[^,，;；\]'\"”]{1,80})",
            combined,
            flags=re.I,
        )
        field = field_match.group("field").strip() if field_match else ""
        return [
            RunnerFailureDiagnostic(
                failure_type="BUSINESS_CONTEXT_MISSING",
                failure_stage="business_value_contract",
                message=(
                    f"字段“{field}”要求使用页面中已存在的业务值，但当前代码没有可靠的非空值、来源或结果校验。"
                    if field
                    else "用例要求使用页面中已存在的业务值，但当前代码没有可靠的非空值、来源或结果校验。"
                ),
                semantic_target={"field": field, "requires_existing_value": True},
                recommended_repair="planner_reexplore_existing_business_value_then_regenerate",
                code_location=_generated_code_location(combined),
                source_line=_source_line(combined),
            ).model_copy(update=_active_page_updates(active_context))
        ]
    patterns: tuple[tuple[str, tuple[str, ...], str], ...] = (
        (
            "GENERATOR_RISK_REJECTED",
            ("generator high-risk locator checks rejected", "g001", "g002", "g003", "g004", "g006", "g007", "g008", "g009", "g010", "g011", "g012"),
            "repair_action_dsl_or_helper_parameters_before_runner",
        ),
        (
            "TEXT_ALIAS_MISMATCH",
            ("text alias mismatch", "no visible button/link matched semantic action", "aliases:"),
            "update_action_aliases_inside_target_scope",
        ),
        (
            "TABLE_COLUMN_NOT_FOUND",
            ("table_column_not_found", "target table column(s) not found"),
            "repair_structured_row_match_column_from_visible_headers",
        ),
        (
            "TABLE_ROW_NOT_FOUND",
            ("could not find a visible table row", "table row not found"),
            "verify_business_context_pagination_and_sorting",
        ),
        (
            "BUSINESS_CONTEXT_MISSING",
            ("business_context_missing", "run context value", "used before it was captured"),
            "capture_stable_business_identifier_before_use",
        ),
        (
            "LOCATOR_AMBIGUOUS",
            ("strict mode violation", "resolved to 2 elements", "resolved to multiple elements", "locator_ambiguous"),
            "add_scope_role_exact_or_business_row",
        ),
        (
            "LOCATOR_HIDDEN",
            ("element is not visible", "locator_hidden", "matching candidates exist but none are visible"),
            "filter_hidden_candidates_and_add_scope",
        ),
        (
            "ELEMENT_DISABLED",
            ("element is not enabled", "element is disabled", "element_disabled"),
            "wait_for_enabled_business_state",
        ),
        (
            "OVERLAY_BLOCKING",
            ("intercepts pointer events", "another element would receive", "overlay_blocking"),
            "dismiss_obstructive_overlay_then_retry_once",
        ),
        (
            "NEW_PAGE_NOT_CAPTURED",
            ("target page, context or browser has been closed", "new page not captured"),
            "capture_popup_or_context_page_and_continue_on_active_page",
        ),
        (
            "AUTH_STATE_EXPIRED",
            ("authentication state expired", "session expired", "please log in again", "请重新登录"),
            "refresh_supported_auth_state",
        ),
        (
            "NAVIGATION_NOT_COMPLETED",
            ("tobeurl", "tohaveurl", "navigation_not_completed"),
            "verify_click_then_wait_for_observed_navigation_state",
        ),
        (
            "POSTCONDITION_FAILED",
            ("expect(locator)", "expected page", "postcondition_failed", "to be visible"),
            "repair_observed_postcondition_without_removing_assertion",
        ),
        (
            "LOCATOR_NOT_FOUND",
            ("could not find visible element", "locator_not_found", "waiting for getby", "no candidate matched"),
            "verify_target_name_role_scope_and_page_state",
        ),
        (
            "STALE_ELEMENT",
            ("element is not attached", "stale_element"),
            "re_resolve_locator_after_page_state_change",
        ),
    )
    for failure_type, markers, recommendation in patterns:
        if any(marker in lower for marker in markers):
            return [
                RunnerFailureDiagnostic(
                    failure_type=failure_type,
                    failure_stage=_failure_stage(combined),
                    message=_headline(combined),
                    recommended_repair=recommendation,
                    code_location=_generated_code_location(combined),
                    source_line=_source_line(combined),
                ).model_copy(update=_active_page_updates(active_context))
            ]
    return [
        RunnerFailureDiagnostic(
            failure_type="UNKNOWN",
            failure_stage="runner",
            message=_headline(combined),
            recommended_repair="inspect_first_failure_and_structured_evidence",
            code_location=_generated_code_location(combined),
            source_line=_source_line(combined),
        ).model_copy(update=_active_page_updates(active_context))
    ]


def diagnostics_as_step_lines(diagnostics: Iterable[RunnerFailureDiagnostic]) -> list[str]:
    return [
        "Runner structured failure: " + diagnostic.model_dump_json(exclude_none=True)
        for diagnostic in diagnostics
    ]


def _failure_stage(text: str) -> str:
    lower = text.lower()
    if "strict mode violation" in lower and "getbytext" in lower:
        if "tobevisible" in lower or re.search(r"expect\s*\([^\n]*getByText", text, flags=re.I):
            return "text_assertion"
        if ".waitfor(" in lower:
            return "text_wait"
        return "text_locator_resolution"
    call_pattern = (
        r"\b(?P<call>expandSidebarGroup|clickSidebarItem|clickTableRowAction|clickTextAndMaybeSwitchPage|"
        r"searchAndSelectResult|searchByLabel|expectModalOpen|expectModalClosed|closeModal|returnFromDetail|"
        r"expectPageOrPanelContains|expectActionCompleted|loginWithFields|ensureExecutionContext)\b"
    )
    enclosing_search_action = re.search(
        r"\bat\s+searchAndSelectResult\b",
        text,
        flags=re.I,
    )
    if enclosing_search_action:
        return "searchAndSelectResult"
    stack_call = re.search(r"^\s*at\s+" + call_pattern, text, flags=re.MULTILINE)
    if stack_call:
        return stack_call.group("call") or "runner"
    call_match = re.search(call_pattern, text)
    if call_match:
        return call_match.group("call") or "runner"
    helper_match = re.search(r"helpers[/\\](?P<helper>[a-zA-Z0-9_-]+)\.ts", text)
    if not helper_match:
        return "runner"
    return (helper_match.group("helper") or "runner").lower()


def _execution_context_diagnostic(
    text: str,
    active_context: dict[str, object],
) -> RunnerFailureDiagnostic | None:
    """Classify a business failure against the actual active page state first."""

    if not text or not active_context:
        return None
    runtime_text = re.split(r"(?ms)^# Test source\s*$", text, maxsplit=1)[0]
    stage = _failure_stage(runtime_text)
    stage_key = stage.casefold()
    lower = runtime_text.lower()
    human_blocked = re.search(
        r"human_blocked:(?P<reason>credentials_invalid|account_locked|captcha_or_mfa|permission_denied)",
        lower,
        flags=re.I,
    )
    if human_blocked:
        reason = human_blocked.group("reason").upper()
        return RunnerFailureDiagnostic(
            failure_type="AUTH_STATE_NOT_READY",
            failure_stage=stage,
            message=f"HUMAN_BLOCKED:{reason} Authentication cannot be recovered automatically from the current page state.",
            semantic_target={"blockedReason": reason},
            candidate_count=0,
            visible_count=0,
            candidates=[],
            recommended_repair="request_human_auth_or_permission_resolution",
            code_location=_generated_code_location(text),
            source_line=_source_line(text),
        ).model_copy(update=_active_page_updates(active_context))
    business_stages = {
        "searchandselectresult",
        "searchbylabel",
        "searchlocator",
        "clickmenuitem",
        "expandsidebargroup",
        "clicksidebaritem",
        "clicktablerowaction",
        "clicktextandmaybeswitchpage",
        "ensureexecutioncontext",
        "execution_context_guard:search",
        "execution_context_guard:menu",
        "execution_context_guard:table",
        "execution_context_guard:business",
    }
    if stage_key == "loginwithfields":
        current_url = str(active_context.get("current_url") or "")
        page_title = str(active_context.get("page_title") or "")
        visible_choices = post_login_choice_labels(runtime_text)
        if visible_choices and post_login_choice_prompt_visible(runtime_text):
            candidates = _visible_post_login_choice_candidates(visible_choices)
            return RunnerFailureDiagnostic(
                failure_type="PORTAL_SELECTION_REQUIRED",
                failure_stage=stage,
                message=(
                    "Login submitted successfully enough to expose a visible destination chooser, but the login "
                    "helper did not recognize that authenticated intermediate state."
                ),
                candidate_count=len(candidates),
                visible_count=len(candidates),
                candidates=candidates,
                recommended_repair="accept_visible_post_login_chooser_then_select_requirement_target",
                current_url=current_url,
                page_title=page_title,
                code_location=_generated_code_location(text),
                source_line=_source_line(text),
            ).model_copy(update=_active_page_updates(active_context))
        return RunnerFailureDiagnostic(
            failure_type="AUTH_STATE_NOT_READY",
            failure_stage=stage,
            message="The login helper did not reach a supported authenticated state before its timeout.",
            recommended_repair="repair_login_transition_from_latest_page_evidence",
            current_url=current_url,
            page_title=page_title,
            code_location=_generated_code_location(text),
            source_line=_source_line(text),
        ).model_copy(update=_active_page_updates(active_context))
    business_failure = stage_key in business_stages or any(
        marker in lower
        for marker in (
            "findstablesearchfield",
            "could not find a visible table row",
            "target table column(s) not found",
            "未找到可稳定识别的搜索框",
        )
    )
    if not business_failure:
        return None

    current_url = str(active_context.get("current_url") or "")
    page_title = str(active_context.get("page_title") or "")
    visible_post_login_choices = post_login_choice_labels(runtime_text)
    portal_prompt_visible = bool(
        visible_post_login_choices and post_login_choice_prompt_visible(runtime_text)
    )
    url_or_title_is_login = bool(
        re.search(r"(?:^|[/#?=&_.-])(?:login|signin|sign-in)(?:$|[/#?=&_.-])", current_url, flags=re.I)
        or re.search(r"login|sign\s*in|登录|登陆", page_title, flags=re.I)
    )
    recovered_navigation = any(
        marker in lower
        for marker in (
            "agent_execution_context_recovered:",
            '"failure_type":"navigation_not_completed"',
            '"failure_type": "navigation_not_completed"',
        )
    )
    missing_precondition = any(
        marker in lower
        for marker in (
            "unique high-confidence candidate was found",
            "未找到可稳定识别的搜索框",
            "required business surface was not ready",
            "required table surface was not found",
            "execution precondition was not met",
        )
    )

    failure_type = ""
    message = ""
    recommended_repair = ""
    candidates: list[dict[str, object]] = []
    if portal_prompt_visible:
        failure_type = "PORTAL_SELECTION_REQUIRED"
        message = (
            "The active page is still waiting for an explicit post-login destination choice; "
            "the business action ran before the intended execution context was ready."
        )
        recommended_repair = "select_intended_visible_choice_then_replay_failed_action"
        candidates = _visible_post_login_choice_candidates(visible_post_login_choices)
    elif url_or_title_is_login:
        failure_type = "AUTH_STATE_NOT_READY"
        message = (
            "The active page is a login surface, so authentication is not ready for the requested business action."
        )
        recommended_repair = "restore_supported_runtime_auth_then_replay_failed_action"
    elif recovered_navigation:
        failure_type = "NAVIGATION_NOT_COMPLETED"
        message = (
            "Authentication or navigation recovery ran, but the active page did not reach the required business state."
        )
        recommended_repair = "reexplore_observed_navigation_state_then_replay_failed_action"
    elif missing_precondition:
        failure_type = "PRECONDITION_NOT_MET"
        message = (
            "The active page lacks the search, menu, or table surface required by the current business action."
        )
        recommended_repair = "restore_execution_precondition_then_replay_failed_action"
    else:
        return None

    return RunnerFailureDiagnostic(
        failure_type=failure_type,
        failure_stage=stage,
        message=message,
        candidate_count=len(candidates),
        visible_count=len(candidates),
        candidates=candidates,
        recommended_repair=recommended_repair,
        code_location=_generated_code_location(text),
        source_line=_source_line(text),
    ).model_copy(update=_active_page_updates(active_context))


def _visible_post_login_choice_candidates(names: list[str]) -> list[dict[str, object]]:
    return [
        {
            "index": index,
            "description": f'visible post-login choice candidate "{name}"',
            "text": name,
            "role": None,
            "visible": True,
        }
        for index, name in enumerate(names, start=1)
    ]


def _native_strict_mode_diagnostic(
    text: str,
    active_context: dict[str, object],
) -> RunnerFailureDiagnostic | None:
    cleaned = re.sub(r"\x1b\[[0-9;]*m", "", text)
    if "strict mode violation" not in cleaned.lower():
        return None
    count_match = re.search(r"resolved\s+to\s+(?P<count>\d+)\s+elements?", cleaned, flags=re.I)
    candidates = _strict_mode_candidates(cleaned)
    count = int(count_match.group("count")) if count_match else len(candidates)
    locator_match = re.search(
        r"(?P<locator>(?:(?:page|activePage)\s*\.\s*)?getByText\([^\n]+?\))",
        cleaned,
        flags=re.I,
    )
    locator = locator_match.group("locator").strip() if locator_match else ""
    target_match = re.search(r"getByText\(\s*(['\"])(?P<text>.*?)\1", locator, flags=re.S | re.I)
    target_text = target_match.group("text") if target_match else ""
    exact_match = re.search(r"\bexact\s*:\s*(true|false)", locator, flags=re.I)
    exact_value: bool | None = None
    if exact_match:
        exact_value = exact_match.group(1).lower() == "true"
    code_location = _generated_code_location(cleaned)
    source_line = _source_line(cleaned)
    stage = _failure_stage("\n".join(part for part in (cleaned, source_line) if part))
    return RunnerFailureDiagnostic(
        failure_type="LOCATOR_AMBIGUOUS",
        failure_stage=stage,
        message=_strict_mode_headline(cleaned),
        semantic_target={
            "type": "text",
            "name": target_text,
        },
        original_strategy={
            "type": "text",
            "locator": locator,
            "exact": exact_value,
            "scope": "activePage" if "activepage" in locator.lower() else "page",
        },
        candidate_count=count,
        visible_count=0,
        candidates=candidates,
        recommended_repair="replace_global_text_assertion_with_observed_url_and_unique_scoped_business_marker",
        code_location=code_location,
        source_line=source_line,
    ).model_copy(update=_active_page_updates(active_context))


def _strict_mode_candidates(text: str) -> list[dict[str, object]]:
    candidates: list[dict[str, object]] = []
    pattern = re.compile(r"^\s*(?P<index>\d+)\)\s*(?P<body>.+)$", flags=re.MULTILINE)
    for match in pattern.finditer(text):
        body = match.group("body").strip()
        description, separator, locator = body.partition(" aka ")
        description = description.strip()
        locator = locator.strip() if separator else ""
        text_match = re.search(r">\s*(?P<text>[^<>]+?)\s*<", description)
        role_match = re.search(r"\brole=[\"'](?P<role>[^\"']+)", description, flags=re.I)
        candidates.append(
            {
                "index": int(match.group("index")),
                "description": description,
                "locator": locator,
                "text": text_match.group("text").strip() if text_match else "",
                "role": role_match.group("role") if role_match else None,
                "visible": None,
            }
        )
    return candidates


def _generated_code_location(text: str) -> str:
    direct_stack_matches = re.finditer(
        r"\bat\s+(?P<path>(?:[A-Za-z]:)?[^\s()\"']*?\.spec\.ts):"
        r"(?P<line>\d+):(?P<column>\d+)",
        text,
        flags=re.I,
    )
    for match in direct_stack_matches:
        return f"{match.group('path')}:{match.group('line')}:{match.group('column')}"

    stack_matches = re.finditer(
        r"^\s*at\s+(?:[^(\r\n]+\()?\s*(?P<path>(?:[A-Za-z]:)?[^\r\n()]*?\.spec\.ts):"
        r"(?P<line>\d+):(?P<column>\d+)\)?\s*$",
        text,
        flags=re.I | re.MULTILINE,
    )
    for match in stack_matches:
        path = match.group("path").strip()
        if "helpers" in path.lower():
            continue
        return f"{path}:{match.group('line')}:{match.group('column')}"

    matches = re.finditer(
        r"(?P<path>(?:[A-Za-z]:)?[^\s()\"']*?\.spec\.ts):(?P<line>\d+):(?P<column>\d+)",
        text,
        flags=re.I,
    )
    for match in matches:
        path = re.sub(r"^\s*(?:at\s+)?", "", match.group("path")).strip()
        if "helpers" in path.lower():
            continue
        return f"{path}:{match.group('line')}:{match.group('column')}"
    return ""


def _source_line(text: str) -> str:
    matches = list(
        re.finditer(r"^\s*>\s*\d+\s*\|\s*(?P<source>.+)$", text, flags=re.MULTILINE)
    )
    business_markers = (
        "ensureExecutionContext",
        "searchAndSelectResult",
        "searchByLabel",
        "clickMenuItem",
        "expandSidebarGroup",
        "clickSidebarItem",
        "clickTableRowAction",
        "clickTextAndMaybeSwitchPage",
        "expect(",
        "getByText",
    )
    for match in matches:
        source = match.group("source").strip()
        if any(marker in source for marker in business_markers):
            return source[:1000]
    if matches:
        source = matches[0].group("source").strip()
        if "throw new Error" not in source and "throwStructuredFailure" not in source:
            return source[:1000]
    for line in text.splitlines():
        if "getByText" in line and any(marker in line for marker in ("expect(", ".waitFor(")):
            return line.strip()[:1000]
    return ""


def _strict_mode_headline(text: str) -> str:
    for line in text.splitlines():
        if "strict mode violation" in line.lower():
            return line.strip()[:1000]
    return _headline(text)


def _active_page_updates(context: dict[str, object]) -> dict[str, object]:
    if not context:
        return {}
    return {
        "current_url": str(context.get("current_url") or ""),
        "page_title": str(context.get("page_title") or ""),
        "screenshot_path": str(context.get("screenshot_path") or ""),
        "page_snapshot_path": str(context.get("page_snapshot_path") or ""),
    }


def _with_active_page_context(
    diagnostic: RunnerFailureDiagnostic,
    context: dict[str, object],
) -> RunnerFailureDiagnostic:
    if not context:
        return diagnostic
    updates = {
        key: value
        for key, value in _active_page_updates(context).items()
        if value and not getattr(diagnostic, key, "")
    }
    return diagnostic.model_copy(update=updates) if updates else diagnostic


def _headline(text: str) -> str:
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", line).strip() for line in text.splitlines()]
    for line in lines:
        if line and any(marker in line.lower() for marker in ("error", "failed", "timeout", "could not", "strict mode")):
            return line[:1000]
    return next((line[:1000] for line in lines if line), "Runner failed without a readable error headline.")


def _deduplicate(diagnostics: Iterable[RunnerFailureDiagnostic]) -> list[RunnerFailureDiagnostic]:
    result: list[RunnerFailureDiagnostic] = []
    seen: set[str] = set()
    for diagnostic in diagnostics:
        key = diagnostic.model_dump_json(exclude_none=True)
        if key in seen:
            continue
        seen.add(key)
        result.append(diagnostic)
    return result
