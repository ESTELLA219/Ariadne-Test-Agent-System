"""Test Architect Agent for decomposing broad requirements into case drafts."""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .action_schema import extract_json_candidate
from .case_drafts import route_covers_draft, save_suite_draft
from .case_identity import normalize_instruction
from .context_budget import compact_previous_output
from .route_assets import apply_route_asset_matches_to_suite  # deprecated compatibility symbol; never called
from .safety import redact_sensitive_text
from .safety import max_permission_mode_enabled
from .schemas import RouteCheckpoint, RouteFragment, TestArchitectResult, TestCaseDraft, TestSuiteDraft, TestTask


ARCHITECT_SYSTEM_PROMPT = """You are the Test Architect Agent in a staged web testing workflow.

Your job is to split one broad testing requirement into shared route fragments
and small, human-reviewable test case drafts that can later be sent to Planner.

Hard rules:
- Do not browse, do not call tools, and do not execute anything.
- Do not generate Playwright code, selectors, Action DSL, CSS, XPath, or MCP refs.
- Do not assume every case is automatable. Mark blocked or risky cases clearly.
- Prefer shared route fragments for common setup/navigation that many cases reuse.
- A route fragment is a safe reusable path such as login -> select portal -> open a feature area.
- Treat each route fragment as an executable smoke checkpoint with evidence. Do not create a separate case draft that only restates the same route endpoint/page-access check unless it adds a distinct terminal action or assertion.
- The route checkpoint must describe the UI state reached at that route's own end. Do not put texts from a later feature/page into an earlier route checkpoint. For example, a route ending at "进入政务门户" must use checkpoint texts visible on the 政务门户/workbench state, not texts from a later "乡村文旅" or feature module page.
- If one route starts after another route's checkpoint, set the child route's depends_on_route to the parent route_id/title.
- depends_on_route is the immediate parent route only. Downstream cases may depend on the leaf route; the system will automatically reuse that route's parent chain.
- Do not create a route fragment that silently assumes a previous page state without declaring depends_on_route.
- Prefer small, mostly read-only cases, but do not make them context-free. Every draft must explicitly say where it starts by using depends_on_route, depends_on_drafts, starts_from, preconditions, or data_requirements.
- Cases that start inside a portal, module, menu, list page, detail page, or business system must depend on the shared route that reaches that state. Do not make them start from login unless the case is specifically testing login.
- Cases may also depend on other case drafts when they need data or state created by a previous case. For example, refund/cancel-ticket cases depend on a successful purchase/ticket-issue case. Put those predecessor case draft ids/titles in depends_on_drafts instead of treating the later case as independent.
- Model lifecycle chains explicitly: purchase/create -> refund/cancel/delete/detail-after-change. A case that verifies a final state such as 已退款, 已删除, 已禁用, or updated details must depend on the case that performed that state change, not only on the shared navigation route.
- Do not silently assume lifecycle data such as an existing order, ticket, product, or created record. If the data is produced by another draft, declare depends_on_drafts; if it must be seeded externally, state it in data_requirements.
- The canonical precondition must be concrete and actionable, for example "已登录并进入政务门户", "已进入乡村文旅票务系统", "已完成购票并生成订单". Avoid empty or generic preconditions.
- State-changing or destructive cases must be marked risk_level "state_changing" or "destructive" and must require human confirmation.
- If high-permission CRUD mode is enabled in the user message, state-changing and destructive cases may be automatable and do not need human confirmation just because they modify data. Still mark risk_level accurately.
- Every draft must have one or more ordered steps. Every step must contain a concrete action and a non-empty expectedResult.
- Generate P0 smoke cases first, then P1/P2 regression cases.
- Avoid duplicates and reuse existing verified cases when they already cover a draft.
- Default requires_human_confirmation to true.
- Keep credentials and secrets out of drafts; refer to TEST_USERNAME/TEST_PASSWORD or environment injection when needed.
- Respect the draft budget from the user message. If the requirement is narrow, produce only the meaningful independent drafts.
- When verified page facts are present in the user message, every route fragment and every draft must include page_evidence with one or more exact short texts copied from those facts. Do not use paraphrases as evidence.

Return one fenced JSON object only:
{
  "summary": "short Chinese summary",
  "route_fragments": [
    {
      "route_id": "short_optional_stable_id_like_government_portal_info_service",
      "scope": "suite",
      "title": "short shared setup title",
      "instruction": "shared setup/navigation goal to send to Planner",
      "depends_on_route": "optional parent route_id/title/end if this route starts after another route",
      "start": "initial_url or logged_in",
      "end": "human-readable checkpoint name",
      "checkpoint": {
        "url_hint": "optional URL fragment",
        "visible_texts": ["text that should be visible at this checkpoint"],
        "notes": "optional note"
      },
      "page_evidence": ["exact short text copied from verified page facts"]
    }
  ],
  "drafts": [
    {
      "name": "short case title",
      "description": "single-case user goal and scope",
      "precondition": "concrete state or setup required before the first step",
      "steps": [
        {
          "action": "one concrete ordered test action",
          "expectedResult": "the observable result for this action"
        }
      ],
      "depends_on_route": "route_id/title/end when this case starts after a shared route",
      "depends_on_drafts": ["draft_id/title of predecessor case when this case needs state created by another draft"],
      "starts_from": "checkpoint name, if any",
      "priority": "P0|P1|P2",
      "risk_level": "readonly|state_changing|destructive|blocked",
      "automatable": true,
      "requires_human_confirmation": true,
      "tags": ["smoke", "portal"],
      "related_verified_case_ids": ["case_xxx"],
      "data_requirements": ["..."],
      "notes": "short note",
      "page_evidence": ["exact short text copied from verified page facts"]
    }
  ]
}
"""


def _existing_verified_case_context(initial_url: str | None, *, limit: int = 12) -> str:
    # Agent-side verified-case discovery was removed.  Keep a deterministic
    # prompt section so older Architect callers do not infer that an empty
    # response means a storage failure; platform graph context is authoritative.
    return "Agent-owned verified case cache is disabled; use only platform-provided graph context."


def _architect_max_drafts() -> int:
    value = os.getenv("ARCHITECT_MAX_DRAFTS", "").strip()
    if not value.isdigit():
        return 12
    return max(3, min(30, int(value)))


def _architect_verified_case_context_limit() -> int:
    value = os.getenv("ARCHITECT_VERIFIED_CASE_CONTEXT_LIMIT", "").strip()
    if not value.isdigit():
        return 6
    return max(0, min(20, int(value)))


def _architect_llm_timeout_seconds() -> int:
    value = os.getenv("ARCHITECT_LLM_TIMEOUT_SECONDS", "").strip()
    if not value.isdigit():
        return 90
    return max(15, min(600, int(value)))


def _drop_route_checkpoint_duplicate_drafts(suite: TestSuiteDraft) -> tuple[TestSuiteDraft, list[str]]:
    if not suite.route_fragments or not suite.drafts:
        return suite, []

    kept: list[TestCaseDraft] = []
    dropped: list[str] = []
    for draft in suite.drafts:
        covering_route = next(
            (route for route in reversed(suite.route_fragments) if route_covers_draft(route, draft)),
            None,
        )
        if covering_route:
            dropped.append(f"{draft.draft_id or draft.title} -> {covering_route.route_id or covering_route.title}")
            continue
        kept.append(draft)

    if not dropped:
        return suite, []
    return suite.model_copy(update={"drafts": kept}), dropped


def _save_architect_suite(
    suite: TestSuiteDraft,
    *,
    provider_id: str,
    model_name: str,
    steps: list[str] | None = None,
    isolated_context: bool = False,
) -> TestSuiteDraft:
    saved = save_suite_draft(suite, llm_provider=provider_id, llm_model=model_name)
    saved, dropped_route_checkpoint_drafts = _drop_route_checkpoint_duplicate_drafts(saved)
    if dropped_route_checkpoint_drafts:
        saved = save_suite_draft(saved, llm_provider=provider_id, llm_model=model_name)
        if steps is not None:
            steps.append(
                "Architect dropped "
                f"{len(dropped_route_checkpoint_drafts)} duplicate route checkpoint draft(s): "
                + "; ".join(dropped_route_checkpoint_drafts)
            )
    if steps is not None:
        steps.append(
            "Architect did not match Agent-owned route assets; prerequisite nodes are supplied by the test platform."
        )
    return saved


def _build_architect_message(
    task: TestTask,
    *,
    max_drafts: int | None = None,
    max_permission_mode: bool | None = None,
    isolated_context: bool = False,
    page_facts: str = "",
) -> str:
    max_drafts = max_drafts or _architect_max_drafts()
    max_drafts = max(3, min(30, int(max_drafts)))
    min_drafts = min(6, max_drafts)
    if max_permission_mode is None:
        max_permission_mode = max_permission_mode_enabled()
    return "\n".join(
        [
            f"Target URL: {task.initial_url or ''}",
            f"Draft budget: produce {min_drafts}-{max_drafts} drafts for broad requirements; produce fewer only if the requirement is narrow.",
            (
                "High-permission CRUD mode: enabled. Include requested create/read/update/delete cases as automatable drafts when the user asks for CRUD coverage. Mark risk_level accurately, but do not mark them blocked solely because they change data."
                if max_permission_mode
                else "High-permission CRUD mode: disabled. Keep state-changing/destructive cases conservative and require human confirmation."
            ),
            "",
            "Broad user requirement:",
            task.instruction.strip(),
            "",
            *(
                [
                    "Verified page facts collected by a separate read-only browser discovery pass:",
                    page_facts,
                    "",
                    "Grounding requirement: draft only cases and route fragments supported by the page facts above. "
                    "Every named menu, search function, list, form, button, page, and navigation target must be traceable "
                    "to those facts. Do not infer common website features that were not observed. If the facts do not "
                    "support part of the broad requirement, omit that case and mention the evidence gap in the summary.",
                    "",
                ]
                if page_facts.strip()
                else []
            ),
            "Existing verified/reusable cases for the same URL:",
            (
                "Persistent Agent case reuse is disabled because this run is owned by an external platform."
                if isolated_context
                else _existing_verified_case_context(
                    task.initial_url,
                    limit=_architect_verified_case_context_limit(),
                )
            ),
            "",
            "Split the broad requirement into shared route fragments and case drafts. "
            "If several drafts repeat login, portal selection, menu navigation, or a feature-area entry, "
            "extract that common path as one route_fragments item and set each dependent draft's depends_on_route. "
            "A route fragment is also an executable smoke checkpoint with screenshots; do not duplicate the same "
            "endpoint/page-access check as a separate draft unless it adds a distinct terminal interaction or assertion. "
            "Checkpoint visible_texts must be texts expected at that route endpoint only, never labels from a later dependent route. "
            "If a route fragment starts from another route's checkpoint, set that route fragment's depends_on_route too; "
            "for example, a route from the workbench into a feature area must depend on the login-and-portal route. "
            "The later Generator can compose the verified route Action DSL with each case Action DSL, so dependent drafts "
            "should focus on the case-specific terminal actions and assertions. "
            "If one business case needs state created by another business case, declare depends_on_drafts. "
            "Typical examples: refund/cancel ticket depends on purchase/issue ticket; order-detail refunded-state checks depend on refund; delete depends on create; edit/update may depend on create when no seeded record is guaranteed. "
            "Every draft should include explicit preconditions so Planner is not asked to rediscover the whole world from a blank starting point.",
        ]
    )


def _coerce_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _normalize_case_steps(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Architect draft steps must be an array when provided.")

    steps: list[dict[str, str]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Architect draft step {index} must be an object.")
        action = str(
            item.get("action")
            or item.get("instruction")
            or item.get("step")
            or ""
        ).strip()
        expected_result = str(
            item.get("expectedResult")
            or item.get("expected_result")
            or item.get("expected")
            or ""
        ).strip()
        if not action or not expected_result:
            raise ValueError(
                f"Architect draft step {index} must include non-empty action and expectedResult."
            )
        steps.append({"action": action, "expectedResult": expected_result})
    return steps


def _normalize_draft_payload(raw: dict[str, Any]) -> dict[str, Any]:
    aliases = {
        "successCriteria": "success_criteria",
        "success_criteria": "success_criteria",
        "riskLevel": "risk_level",
        "risk_level": "risk_level",
        "requiresHumanConfirmation": "requires_human_confirmation",
        "requires_human_confirmation": "requires_human_confirmation",
        "relatedVerifiedCaseIds": "related_verified_case_ids",
        "related_verified_case_ids": "related_verified_case_ids",
        "dataRequirements": "data_requirements",
        "data_requirements": "data_requirements",
        "dependsOnRoute": "depends_on_route",
        "depends_on_route": "depends_on_route",
        "depends_on_setup": "depends_on_route",
        "setup_id": "depends_on_route",
        "dependsOnDraft": "depends_on_drafts",
        "depends_on_draft": "depends_on_drafts",
        "dependsOnDrafts": "depends_on_drafts",
        "depends_on_drafts": "depends_on_drafts",
        "depends_on_cases": "depends_on_drafts",
        "dependsOnCases": "depends_on_drafts",
        "depends_on_case": "depends_on_drafts",
        "parentDraft": "depends_on_drafts",
        "parent_draft": "depends_on_drafts",
        "prerequisiteCases": "depends_on_drafts",
        "prerequisite_cases": "depends_on_drafts",
        "startsFrom": "starts_from",
        "starts_from": "starts_from",
        "pageEvidence": "page_evidence",
        "page_evidence": "page_evidence",
    }
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        normalized[aliases.get(key, key)] = value

    steps = _normalize_case_steps(normalized.get("steps"))
    title = str(normalized.get("name") or normalized.get("title") or "").strip()
    instruction = str(
        normalized.get("description")
        or normalized.get("instruction")
        or normalized.get("goal")
        or "\n".join(step["action"] for step in steps)
        or ""
    ).strip()
    if not title and instruction:
        title = instruction[:60]
    normalized["title"] = title
    normalized["instruction"] = instruction
    normalized["steps"] = steps
    normalized["priority"] = str(normalized.get("priority") or "P1").upper()
    if normalized["priority"] not in {"P0", "P1", "P2"}:
        normalized["priority"] = "P1"

    risk_level = str(normalized.get("risk_level") or "readonly").lower()
    if risk_level not in {"readonly", "state_changing", "destructive", "blocked"}:
        risk_level = "readonly"
    normalized["risk_level"] = risk_level
    normalized["automatable"] = bool(normalized.get("automatable", risk_level != "blocked"))
    normalized["requires_human_confirmation"] = bool(normalized.get("requires_human_confirmation", True))
    canonical_preconditions = _coerce_list(normalized.get("precondition"))
    legacy_preconditions = _coerce_list(normalized.get("preconditions"))
    normalized["preconditions"] = canonical_preconditions or legacy_preconditions
    normalized["success_criteria"] = (
        [step["expectedResult"] for step in steps]
        if steps
        else _coerce_list(normalized.get("success_criteria"))
    )
    for key in ("tags", "related_verified_case_ids", "data_requirements", "page_evidence"):
        normalized[key] = _coerce_list(normalized.get(key))
    normalized["depends_on_route"] = str(normalized.get("depends_on_route") or "").strip()
    normalized["depends_on_drafts"] = _coerce_list(normalized.get("depends_on_drafts"))
    normalized["starts_from"] = str(normalized.get("starts_from") or "").strip()
    normalized["notes"] = str(normalized.get("notes") or "").strip()
    return normalized


def _normalize_checkpoint_payload(value: Any) -> RouteCheckpoint:
    if isinstance(value, dict):
        return RouteCheckpoint(
            url_hint=str(value.get("url_hint") or value.get("urlHint") or "").strip(),
            visible_texts=_coerce_list(value.get("visible_texts") or value.get("visibleTexts")),
            notes=str(value.get("notes") or "").strip(),
        )
    if isinstance(value, str) and value.strip():
        return RouteCheckpoint(notes=value.strip())
    return RouteCheckpoint()


def _normalize_route_payload(raw: dict[str, Any]) -> dict[str, Any]:
    aliases = {
        "routeId": "route_id",
        "route_id": "route_id",
        "setup_id": "route_id",
        "setupId": "route_id",
        "dependsOnRoute": "depends_on_route",
        "depends_on_route": "depends_on_route",
        "depends_on_setup": "depends_on_route",
        "parentRoute": "depends_on_route",
        "parent_route": "depends_on_route",
        "visibleTexts": "visible_texts",
        "urlHint": "url_hint",
        "pageEvidence": "page_evidence",
        "page_evidence": "page_evidence",
    }
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        normalized[aliases.get(key, key)] = value

    title = str(normalized.get("title") or normalized.get("name") or "").strip()
    instruction = str(normalized.get("instruction") or normalized.get("goal") or normalized.get("description") or "").strip()
    if not title and instruction:
        title = instruction[:60]
    normalized["title"] = title
    normalized["instruction"] = instruction
    normalized["route_id"] = str(normalized.get("route_id") or "").strip()
    normalized["depends_on_route"] = str(normalized.get("depends_on_route") or "").strip()
    scope = str(normalized.get("scope") or "suite").lower()
    normalized["scope"] = scope if scope in {"suite", "site", "global"} else "suite"
    normalized["start"] = str(normalized.get("start") or "").strip()
    normalized["end"] = str(normalized.get("end") or normalized.get("checkpoint_name") or "").strip()
    checkpoint_payload = normalized.get("checkpoint")
    checkpoint = _normalize_checkpoint_payload(checkpoint_payload)
    if not checkpoint.visible_texts:
        checkpoint = checkpoint.model_copy(update={"visible_texts": _coerce_list(normalized.get("visible_texts"))})
    if not checkpoint.url_hint:
        checkpoint = checkpoint.model_copy(update={"url_hint": str(normalized.get("url_hint") or "").strip()})
    normalized["checkpoint"] = checkpoint
    normalized["page_evidence"] = _coerce_list(normalized.get("page_evidence"))
    return normalized


def _route_implies_previous_context(route: RouteFragment) -> bool:
    start_text = route.start.lower()
    instruction_text = route.instruction.lower()
    text = f"{start_text}\n{instruction_text}"
    independent_markers = (
        "initial",
        "initial_url",
        "start url",
        "login page",
        "\u767b\u5f55\u9875",
        "\u521d\u59cb",
    )
    if any(marker in text for marker in independent_markers):
        return False
    dependent_start_markers = (
        "workbench",
        "portal",
        "menu",
        "checkpoint",
        "\u5de5\u4f5c\u53f0",
        "\u95e8\u6237",
        "\u83dc\u5355",
        "\u9875\u9762",
        "\u5165\u53e3",
    )
    dependent_instruction_markers = (
        "from ",
        "after ",
        "checkpoint",
        "workbench",
        "\u4ece",
        "\u5728\u5de5\u4f5c\u53f0",
        "\u5728\u95e8\u6237",
        "\u5728\u9875\u9762",
        "\u5de5\u4f5c\u53f0",
        "\u9875\u9762",
        "\u5165\u53e3",
    )
    return any(marker in start_text for marker in dependent_start_markers) or any(
        marker in instruction_text for marker in dependent_instruction_markers
    )


def _infer_route_dependencies(routes: list[RouteFragment]) -> list[RouteFragment]:
    inferred: list[RouteFragment] = []
    for route in routes:
        if inferred and not route.depends_on_route and _route_implies_previous_context(route):
            parent = inferred[-1]
            parent_ref = parent.route_id or parent.title or parent.end
            route = route.model_copy(update={"depends_on_route": parent_ref})
        inferred.append(route)
    return inferred


def _page_facts_evidence_corpus(page_facts: str) -> str:
    try:
        payload = json.loads(page_facts)
    except (json.JSONDecodeError, TypeError):
        return ""

    values: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str):
            values.append(" ".join(value.lower().split()))

    visit(payload)
    return "\n".join(values)


def _validate_page_evidence(
    *,
    routes: list[RouteFragment],
    drafts: list[TestCaseDraft],
    page_facts: str,
) -> None:
    if not page_facts.strip():
        return
    corpus = _page_facts_evidence_corpus(page_facts)
    missing: list[str] = []
    unsupported: list[str] = []
    for label, items in (("route", routes), ("draft", drafts)):
        for item in items:
            evidence = [" ".join(value.lower().split()) for value in item.page_evidence if value.strip()]
            if not evidence:
                missing.append(f"{label}:{item.title}")
                continue
            invalid = [value for value in evidence if value not in corpus]
            if invalid:
                unsupported.append(f"{label}:{item.title} -> {invalid[0]}")
    if missing:
        raise ValueError("Missing exact page_evidence for: " + "; ".join(missing[:8]))
    if unsupported:
        raise ValueError("page_evidence was not found in verified page facts: " + "; ".join(unsupported[:8]))


def _parse_architect_payload(
    raw_text: str,
    task: TestTask,
    *,
    page_facts: str = "",
) -> tuple[str, list[RouteFragment], list[TestCaseDraft]]:
    candidate = extract_json_candidate(raw_text)
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Architect output is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Architect output must be a JSON object.")

    summary = str(payload.get("summary") or "").strip()
    route_payloads = (
        payload.get("route_fragments")
        or payload.get("routeFragments")
        or payload.get("shared_setups")
        or payload.get("sharedSetups")
        or []
    )
    if route_payloads and not isinstance(route_payloads, list):
        raise ValueError("Architect route_fragments must be an array when provided.")

    routes: list[RouteFragment] = []
    for item in route_payloads[:10]:
        if not isinstance(item, dict):
            continue
        routes.append(RouteFragment.model_validate(_normalize_route_payload(item)))
    routes = _infer_route_dependencies(routes)

    draft_payloads = payload.get("drafts") or payload.get("cases") or payload.get("case_drafts")
    if not isinstance(draft_payloads, list):
        raise ValueError("Architect output must include a drafts array.")

    drafts: list[TestCaseDraft] = []
    for item in draft_payloads[:30]:
        if not isinstance(item, dict):
            continue
        draft = TestCaseDraft.model_validate(_normalize_draft_payload(item))
        drafts.append(draft)
    if not drafts:
        raise ValueError("Architect output did not contain any valid case drafts.")
    _validate_page_evidence(routes=routes, drafts=drafts, page_facts=page_facts)
    return summary or f"Generated {len(drafts)} test case drafts.", routes, drafts


def _is_timeout_like(exc: BaseException) -> bool:
    stack = [exc]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        text = str(current).lower()
        if isinstance(current, (asyncio.TimeoutError, TimeoutError)) or "timed out" in text or "timeout" in text:
            return True
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
    return False


def _fallback_scope_items(requirement: str) -> list[str]:
    quoted = re.findall(r"[“\"'`](.*?)[”\"'`]", requirement)
    bullets = []
    for line in requirement.splitlines():
        cleaned = re.sub(r"^\s*[-*•\d.、]+", "", line).strip()
        if cleaned and len(cleaned) <= 40 and cleaned not in bullets:
            bullets.append(cleaned)
    items = [item.strip() for item in [*quoted, *bullets] if item.strip()]
    filtered: list[str] = []
    ignored = {"1", "true", "false", "readonly", "P0", "P1", "P2"}
    for item in items:
        if item in ignored or item in filtered:
            continue
        if any(secret_marker in item.lower() for secret_marker in ("password", "token", "secret", "密码")):
            continue
        filtered.append(item)
    return filtered[:12]


def _local_fallback_drafts(task: TestTask, *, reason: str) -> tuple[str, list[TestCaseDraft]]:
    requirement = task.instruction.strip()
    scope_items = _fallback_scope_items(requirement)
    drafts: list[TestCaseDraft] = [
        TestCaseDraft(
            title="登录与首页可访问冒烟",
            instruction=(
                "验证用户可以打开目标系统并完成登录；登录后应进入首页、工作台或门户选择页。"
                "只做只读验证，不创建、不编辑、不删除、不提交业务数据。"
            ),
            priority="P0",
            risk_level="readonly",
            automatable=True,
            requires_human_confirmation=True,
            preconditions=["测试账号、密码和验证码等登录数据由环境变量或人工安全注入。"],
            success_criteria=["登录后页面不再停留在登录页。", "页面可见首页、工作台、门户或主导航中的至少一个关键元素。"],
            tags=["smoke", "login"],
            notes=f"Local fallback draft because Architect LLM call timed out: {reason}",
        ),
        TestCaseDraft(
            title="主导航与只读入口冒烟",
            instruction=(
                "验证登录后的主导航、门户入口、工作台快捷入口或左侧菜单可以正常展示。"
                "只点击明显只读的导航入口，不点击新增、编辑、删除、保存、提交、发布、禁用或下架。"
            ),
            priority="P0",
            risk_level="readonly",
            automatable=True,
            requires_human_confirmation=True,
            success_criteria=["页面可见主导航、门户入口、工作台快捷入口或左侧菜单。", "没有 404、500、空白页或服务错误。"],
            tags=["smoke", "navigation"],
            notes="Local fallback draft; review and specialize before Planner.",
        ),
    ]

    for item in scope_items:
        drafts.append(
            TestCaseDraft(
                title=f"{item}页面只读冒烟",
                instruction=(
                    f"验证用户可以从系统导航进入“{item}”相关页面或入口，并确认页面关键内容正常加载。"
                    "只做只读验证，不执行新增、编辑、删除、保存、提交、发布、禁用或下架。"
                ),
                priority="P1" if len(drafts) > 4 else "P0",
                risk_level="readonly",
                automatable=True,
                requires_human_confirmation=True,
                success_criteria=[f"页面或区域可见“{item}”相关标题、菜单、表格或内容。", "页面没有明显服务错误或空白状态。"],
                tags=["smoke", "scope"],
                notes="Local fallback draft from quoted/bulleted scope item; review before Planner.",
            )
        )

    if len(drafts) < 5:
        drafts.extend(
            [
                TestCaseDraft(
                    title="核心列表加载冒烟",
                    instruction=(
                        "验证需求范围内的核心列表页可以加载，表头、筛选区或列表数据区域可见。"
                        "如果列表为空，应记录为测试数据前置条件，不执行数据创建。"
                    ),
                    priority="P1",
                    risk_level="readonly",
                    automatable=True,
                    requires_human_confirmation=True,
                    success_criteria=["列表页可访问。", "表头、筛选区、空状态或数据行至少一种列表状态可见。"],
                    tags=["regression", "list"],
                    notes="Local fallback draft; specialize target list before Planner.",
                ),
                TestCaseDraft(
                    title="查看详情与关闭窗口冒烟",
                    instruction=(
                        "验证需求范围内的只读列表可以点击一条记录的“查看”操作，查看窗口、弹窗或抽屉出现后可以关闭，"
                        "关闭后回到列表页。不点击编辑、删除、保存、提交等会改变数据的操作。"
                    ),
                    priority="P1",
                    risk_level="readonly",
                    automatable=True,
                    requires_human_confirmation=True,
                    success_criteria=["点击查看后出现详情窗口、弹窗、抽屉或详情页。", "关闭后详情容器消失或返回列表页。"],
                    tags=["regression", "modal", "readonly"],
                    notes="Local fallback draft; specialize row target before Planner.",
                ),
            ]
        )

    summary = "大模型调用超时，已生成本地兜底 case drafts；这些草稿需要人工确认和细化后再进入 Planner。"
    return summary, drafts[:30]


async def draft_test_cases(
    *,
    task: TestTask,
    provider_id: str,
    model_name: str,
    max_drafts: int | None = None,
    max_permission_mode: bool | None = None,
    isolated_context: bool = False,
    page_facts: str = "",
) -> TestArchitectResult:
    from .graph import _create_model, _message_text

    model = _create_model(provider_id, model_name)
    steps = [
        "已根据登录后自动探索得到的真实页面事实开始拆分。"
        if page_facts.strip()
        else "Test Architect analyzed the broad requirement without browser exploration."
    ]
    raw_output = ""

    try:
        response = await asyncio.wait_for(
            model.ainvoke(
                [
                SystemMessage(content=ARCHITECT_SYSTEM_PROMPT),
                HumanMessage(
                    content=_build_architect_message(
                        task,
                        max_drafts=max_drafts,
                        max_permission_mode=max_permission_mode,
                        isolated_context=isolated_context,
                        page_facts=page_facts,
                    )
                ),
                ]
            ),
            timeout=_architect_llm_timeout_seconds(),
        )
        model_output = _message_text(response).strip()
        raw_output = redact_sensitive_text(model_output)
    except Exception as exc:
        if not _is_timeout_like(exc):
            raise
        if page_facts.strip():
            return TestArchitectResult(
                success=False,
                summary="页面探索已完成，但拆分模型响应超时。",
                steps=[*steps, "为避免生成缺少事实依据的用例，本次没有启用本地猜测性兜底。"],
                error="拆分模型响应超时，请稍后重试或选择响应更快的模型。",
            )
        summary, drafts = _local_fallback_drafts(task, reason=redact_sensitive_text(str(exc) or type(exc).__name__))
        suite = TestSuiteDraft(
            source_requirement=task.instruction.strip(),
            initial_url=task.initial_url,
            llm_provider=provider_id,
            llm_model=model_name,
            drafts=drafts,
        )
        suite = _save_architect_suite(
            suite,
            provider_id=provider_id,
            model_name=model_name,
            steps=steps,
            isolated_context=isolated_context,
        )
        steps.extend(
            [
                "Architect LLM call timed out before returning JSON.",
                f"Local fallback produced {len(suite.drafts)} conservative case drafts.",
                "Fallback drafts are stored separately from Runner-verified cases and require human confirmation.",
            ]
        )
        return TestArchitectResult(
            success=True,
            summary=summary,
            suite_id=suite.suite_id,
            suite=suite,
            raw_output=f"Architect LLM timeout; local fallback used.\n\nReason: {redact_sensitive_text(str(exc) or type(exc).__name__)}",
            steps=steps,
        )

    try:
        summary, routes, drafts = _parse_architect_payload(model_output, task, page_facts=page_facts)
    except Exception as first_error:
        steps.append("Architect output failed validation; requesting one JSON repair attempt.")
        repair_response = await asyncio.wait_for(
            model.ainvoke(
                [
                    SystemMessage(content=ARCHITECT_SYSTEM_PROMPT),
                    HumanMessage(
                        content="\n\n".join(
                            [
                            _build_architect_message(
                                task,
                                max_drafts=max_drafts,
                                max_permission_mode=max_permission_mode,
                                isolated_context=isolated_context,
                                page_facts=page_facts,
                            ),
                                "The previous output was invalid. Return corrected JSON only.",
                                f"Validation error: {first_error}",
                                "Previous output:",
                                compact_previous_output(model_output, max_tokens=3_000),
                            ]
                        )
                    ),
                ]
            ),
            timeout=_architect_llm_timeout_seconds(),
        )
        repair_output = _message_text(repair_response).strip()
        raw_output = f"{raw_output}\n\n--- Architect JSON repair attempt ---\n\n{redact_sensitive_text(repair_output)}"
        try:
            summary, routes, drafts = _parse_architect_payload(repair_output, task, page_facts=page_facts)
        except Exception as second_error:
            return TestArchitectResult(
                success=False,
                summary="Test Architect failed to produce schema-valid case drafts.",
                raw_output=raw_output,
                steps=steps,
                error=str(second_error),
            )

    suite = TestSuiteDraft(
        source_requirement=task.instruction.strip(),
        initial_url=task.initial_url,
        llm_provider=provider_id,
        llm_model=model_name,
        route_fragments=routes,
        drafts=drafts,
    )
    suite = _save_architect_suite(
        suite,
        provider_id=provider_id,
        model_name=model_name,
        steps=steps,
        isolated_context=isolated_context,
    )
    steps.extend(
        [
            (
                f"已依据真实页面事实生成 {len(suite.route_fragments)} 个公共路径和 {len(suite.drafts)} 条待编辑用例。"
                if page_facts.strip()
                else f"Test Architect produced {len(suite.route_fragments)} shared route fragment(s) and {len(suite.drafts)} case drafts."
            ),
            "拆分结果已保存为可人工编辑的草稿。" if page_facts.strip() else "Drafts were stored separately from Runner-verified cases.",
            "保存到项目层级前仍需人工确认。" if page_facts.strip() else "Human confirmation is required before any draft enters Planner.",
        ]
    )
    return TestArchitectResult(
        success=True,
        summary=summary,
        suite_id=suite.suite_id,
        suite=suite,
        raw_output=raw_output,
        steps=steps,
    )
