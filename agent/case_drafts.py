"""Storage for Architect-created test case drafts.

Draft suites are human-reviewable requirement candidates. Durable verified
cases and prerequisite relationships belong to the external test platform; the
Agent does not promote drafts into a local reusable case cache.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable

from .case_identity import normalize_instruction, normalize_url
from .safety import redact_sensitive_text
from .schemas import RouteFragment, TestCaseDraft, TestSuiteDraft
from .paths import PROJECT_ROOT, RUNTIME_ROOT


CASE_DRAFTS_DIR = RUNTIME_ROOT / "case_drafts"
VERIFIED_STATUSES = {"saved_verified", "verified"}
ROUTE_COVERED_STATUS = "route_covered"
APPROVED_OR_LATER_STATUSES = {
    "approved",
    "queued",
    "loaded",
    "planned",
    "generated",
    ROUTE_COVERED_STATUS,
    "runner_passed",
    *VERIFIED_STATUSES,
}


def _json_key(initial_url: str | None, source_requirement: str) -> str:
    return json.dumps(
        {
            "target_url": normalize_url(initial_url),
            "source_requirement": normalize_instruction(source_requirement),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def suite_id_for(initial_url: str | None, source_requirement: str) -> str:
    digest = hashlib.sha256(_json_key(initial_url, source_requirement).encode("utf-8")).hexdigest()
    return f"suite_{digest[:16]}"


def draft_id_for(suite_id: str, instruction: str, index: int = 0) -> str:
    digest = hashlib.sha256(
        json.dumps(
            {
                "suite_id": suite_id,
                "instruction": normalize_instruction(instruction),
                "index": index,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return f"draft_{digest[:12]}"


def route_id_for(suite_id: str, instruction: str, index: int = 0) -> str:
    digest = hashlib.sha256(
        json.dumps(
            {
                "suite_id": suite_id,
                "instruction": normalize_instruction(instruction),
                "index": index,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return f"route_{digest[:12]}"


def _normalized_alias(value: str) -> str:
    return normalize_instruction(value)


def _add_alias(aliases: dict[str, str], alias: str, target_id: str) -> None:
    cleaned = alias.strip()
    if not cleaned:
        return
    aliases[cleaned] = target_id
    normalized = _normalized_alias(cleaned)
    if normalized:
        aliases[normalized] = target_id


def suite_dir_for(suite_id: str) -> Path:
    return CASE_DRAFTS_DIR / suite_id


def suite_path_for(suite_id: str) -> Path:
    return suite_dir_for(suite_id) / "suite.json"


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


def _draft_text(draft: TestCaseDraft) -> str:
    return "\n".join(
        [
            draft.title,
            draft.instruction,
            draft.starts_from,
            "\n".join(draft.preconditions),
            "\n".join(draft.success_criteria),
            "\n".join(draft.data_requirements),
            draft.notes,
            " ".join(draft.tags),
        ]
    ).lower()


def _text_has_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker.lower() in text for marker in markers)


DRAFT_DEPENDENT_LIFECYCLE_MARKERS = (
    "refund",
    "return ticket",
    "cancel ticket",
    "cancel order",
    "void ticket",
    "void order",
    "退票",
    "退款",
    "取消订单",
    "取消购票",
    "订单取消",
    "作废",
    "撤销",
)

DRAFT_REFUND_VERIFICATION_MARKERS = (
    "refunded",
    "refund status",
    "refund detail",
    "no refund action",
    "已退款",
    "退款成功",
    "退款详情",
    "不再显示退票",
    "没有退票",
    "无退票",
)

DRAFT_REFUND_SOURCE_MARKERS = (
    "refund",
    "return ticket",
    "cancel ticket",
    "退票",
    "退款",
    "提交退票",
)

DRAFT_PURCHASE_SOURCE_MARKERS = (
    "purchase",
    "buy ticket",
    "book ticket",
    "issue ticket",
    "create order",
    "place order",
    "payment",
    "购票",
    "买票",
    "出票",
    "下单",
    "创建订单",
    "生成订单",
    "支付",
)

DRAFT_ORDER_AFTER_PURCHASE_MARKERS = (
    "order list",
    "order detail",
    "unified order",
    "purchased order",
    "latest order",
    "订单列表",
    "订单详情",
    "统一订单",
    "刚购入",
    "刚购买",
    "购入的票",
    "购买的票",
    "新订单",
)

DRAFT_DELETE_MARKERS = (
    "delete",
    "remove",
    "删除",
    "移除",
)

DRAFT_CREATE_SOURCE_MARKERS = (
    "create",
    "add",
    "new",
    "新增",
    "新建",
    "创建",
    "添加",
)

DRAFT_UPDATE_MARKERS = (
    "edit",
    "update",
    "modify",
    "编辑",
    "修改",
    "更新",
)


def _infer_draft_dependencies(draft: TestCaseDraft, previous_drafts: list[TestCaseDraft]) -> list[str]:
    text = _draft_text(draft)
    source_marker_sets: list[tuple[str, ...]] = []
    if _text_has_any(text, DRAFT_REFUND_VERIFICATION_MARKERS):
        source_marker_sets.extend([DRAFT_REFUND_SOURCE_MARKERS, DRAFT_PURCHASE_SOURCE_MARKERS])
    if _text_has_any(text, DRAFT_DEPENDENT_LIFECYCLE_MARKERS):
        source_marker_sets.append(DRAFT_PURCHASE_SOURCE_MARKERS)
    elif _text_has_any(text, DRAFT_ORDER_AFTER_PURCHASE_MARKERS):
        source_marker_sets.append(DRAFT_PURCHASE_SOURCE_MARKERS)
    elif _text_has_any(text, DRAFT_DELETE_MARKERS):
        source_marker_sets.append(DRAFT_CREATE_SOURCE_MARKERS)
    elif _text_has_any(text, DRAFT_UPDATE_MARKERS) and "existing" not in text and "已有" not in text:
        source_marker_sets.append(DRAFT_CREATE_SOURCE_MARKERS)

    if not source_marker_sets:
        return []

    for source_markers in source_marker_sets:
        for previous in reversed(previous_drafts):
            previous_text = _draft_text(previous)
            if _text_has_any(previous_text, source_markers):
                return [previous.draft_id]
    return []


DRAFT_POST_ROUTE_MARKERS = (
    "list",
    "detail",
    "order",
    "ticket",
    "menu",
    "sidebar",
    "module",
    "system",
    "点击",
    "列表",
    "详情",
    "订单",
    "票务",
    "菜单",
    "侧栏",
    "模块",
    "系统",
    "查看",
)


def _route_dependency_phrases(route: RouteFragment) -> list[str]:
    phrases = [
        route.route_id,
        route.title,
        route.end,
        route.checkpoint.url_hint,
        route.checkpoint.notes,
        *route.checkpoint.visible_texts,
    ]
    normalized: list[str] = []
    for phrase in phrases:
        cleaned = normalize_instruction(str(phrase or ""))
        if len(cleaned) >= 3 and cleaned not in normalized:
            normalized.append(cleaned)
    return normalized


def _infer_draft_route_dependency(draft: TestCaseDraft, routes: list[RouteFragment]) -> str:
    if not routes:
        return ""

    draft_text = normalize_instruction(_draft_text(draft))
    best_route = ""
    best_score = 0
    for route in routes:
        score = sum(1 for phrase in _route_dependency_phrases(route) if phrase and phrase in draft_text)
        if score > best_score:
            best_route = route.route_id
            best_score = score
    if best_route:
        return best_route

    if _text_has_any(_draft_text(draft), DRAFT_POST_ROUTE_MARKERS):
        return routes[-1].route_id
    return ""


def _route_chain_label(routes: list[RouteFragment], route_id: str) -> str:
    by_id = {route.route_id: route for route in routes}
    chain: list[str] = []
    seen: set[str] = set()
    current_id = route_id
    while current_id and current_id not in seen:
        seen.add(current_id)
        route = by_id.get(current_id)
        if not route:
            break
        chain.append(route.title or route.route_id)
        current_id = route.depends_on_route
    return " -> ".join(reversed(chain))


def _order_routes_by_dependency(routes: list[RouteFragment]) -> list[RouteFragment]:
    if len(routes) <= 1:
        return list(routes)

    route_ids = {route.route_id for route in routes if route.route_id}
    remaining = list(routes)
    ordered: list[RouteFragment] = []
    emitted_ids: set[str] = set()
    while remaining:
        progressed = False
        next_remaining: list[RouteFragment] = []
        for route in remaining:
            dependency = route.depends_on_route.strip()
            if not dependency or dependency not in route_ids or dependency in emitted_ids:
                ordered.append(route)
                if route.route_id:
                    emitted_ids.add(route.route_id)
                progressed = True
            else:
                next_remaining.append(route)
        if not progressed:
            ordered.extend(next_remaining)
            break
        remaining = next_remaining
    return ordered


def _draft_dependencies_satisfied(draft: TestCaseDraft, emitted_draft_ids: set[str]) -> bool:
    return all(dependency_id in emitted_draft_ids for dependency_id in draft.depends_on_drafts)


def _interleaved_execution_sequence(
    routes: list[RouteFragment],
    drafts: list[TestCaseDraft],
) -> list[tuple[str, str]]:
    sequence: list[tuple[str, str]] = []
    emitted_draft_ids: set[str] = set()

    for route in routes:
        sequence.append(("route", route.route_id))
        while True:
            progressed = False
            for draft in drafts:
                if draft.draft_id in emitted_draft_ids:
                    continue
                if draft.depends_on_route != route.route_id:
                    continue
                if not _draft_dependencies_satisfied(draft, emitted_draft_ids):
                    continue
                sequence.append(("draft", draft.draft_id))
                emitted_draft_ids.add(draft.draft_id)
                progressed = True
            if not progressed:
                break

    while True:
        progressed = False
        for draft in drafts:
            if draft.draft_id in emitted_draft_ids:
                continue
            if not _draft_dependencies_satisfied(draft, emitted_draft_ids):
                continue
            sequence.append(("draft", draft.draft_id))
            emitted_draft_ids.add(draft.draft_id)
            progressed = True
        if not progressed:
            break

    for draft in drafts:
        if draft.draft_id not in emitted_draft_ids:
            sequence.append(("draft", draft.draft_id))
            emitted_draft_ids.add(draft.draft_id)
    return sequence


def _assign_execution_order(
    routes: list[RouteFragment],
    drafts: list[TestCaseDraft],
) -> tuple[list[RouteFragment], list[TestCaseDraft]]:
    ordered_routes = _order_routes_by_dependency(routes)
    items: dict[tuple[str, str], RouteFragment | TestCaseDraft] = {
        **{("route", route.route_id): route for route in ordered_routes},
        **{("draft", draft.draft_id): draft for draft in drafts},
    }
    default_sequence = _interleaved_execution_sequence(ordered_routes, drafts)
    default_rank = {key: index for index, key in enumerate(default_sequence, start=1)}
    all_explicit = bool(items) and all(item.execution_order > 0 for item in items.values())

    def dependencies(key: tuple[str, str]) -> set[tuple[str, str]]:
        item = items[key]
        if key[0] == "route":
            dependency = str(getattr(item, "depends_on_route", "") or "").strip()
            candidate = ("route", dependency)
            return {candidate} if dependency and candidate in items else set()
        route_dependency = str(getattr(item, "depends_on_route", "") or "").strip()
        result = {("route", route_dependency)} if route_dependency and ("route", route_dependency) in items else set()
        result.update(
            ("draft", dependency)
            for dependency in list(getattr(item, "depends_on_drafts", []) or [])
            if dependency and ("draft", dependency) in items
        )
        return result

    def priority(key: tuple[str, str]) -> tuple[int, int, int]:
        item = items[key]
        explicit = int(getattr(item, "execution_order", 0) or 0)
        if all_explicit:
            return (explicit, default_rank.get(key, len(items) + 1), 0 if key[0] == "route" else 1)
        # Architect commonly numbers only shared routes. In that case the
        # dependency-aware default interleaving is the source of truth, so
        # missing draft numbers cannot be pushed behind every route.
        return (default_rank.get(key, len(items) + 1), explicit or len(items) + 1, 0 if key[0] == "route" else 1)

    remaining = set(items)
    emitted: set[tuple[str, str]] = set()
    sequence: list[tuple[str, str]] = []
    while remaining:
        available = [key for key in remaining if dependencies(key) <= emitted]
        if not available:
            # Preserve deterministic output even for malformed dependency cycles;
            # the cycle remains visible in the suite data for diagnostics.
            available = list(remaining)
        chosen = min(available, key=priority)
        sequence.append(chosen)
        emitted.add(chosen)
        remaining.remove(chosen)

    order_by_key = {key: index for index, key in enumerate(sequence, start=1)}
    return (
        [
            route.model_copy(update={"execution_order": order_by_key.get(("route", route.route_id), index)})
            for index, route in enumerate(ordered_routes, start=1)
        ],
        [
            draft.model_copy(update={"execution_order": order_by_key.get(("draft", draft.draft_id), len(ordered_routes) + index)})
            for index, draft in enumerate(drafts, start=1)
        ],
    )


def _append_precondition(preconditions: list[str], value: str) -> None:
    cleaned = value.strip()
    if not cleaned:
        return
    normalized_existing = {normalize_instruction(item) for item in preconditions}
    if normalize_instruction(cleaned) not in normalized_existing:
        preconditions.append(cleaned)


def _augment_draft_preconditions(
    draft: TestCaseDraft,
    *,
    depends_on_route: str,
    depends_on_drafts: list[str],
    routes: list[RouteFragment],
    previous_drafts: list[TestCaseDraft],
) -> list[str]:
    preconditions = list(draft.preconditions)
    if depends_on_route:
        route = next((item for item in routes if item.route_id == depends_on_route), None)
        if route:
            chain_label = _route_chain_label(routes, depends_on_route)
            checkpoint = route.end or route.title or route.route_id
            _append_precondition(preconditions, f"已完成共享路径：{chain_label}，到达「{checkpoint}」。")
    previous_by_id = {item.draft_id: item for item in previous_drafts}
    for dependency_id in depends_on_drafts:
        dependency = previous_by_id.get(dependency_id)
        if dependency:
            _append_precondition(preconditions, f"前置用例「{dependency.title}」已通过并产生所需业务状态。")
    return preconditions


def assign_draft_ids(suite: TestSuiteDraft) -> TestSuiteDraft:
    suite_id = suite.suite_id or suite_id_for(suite.initial_url, suite.source_requirement)
    route_aliases: dict[str, str] = {}
    seen_routes: set[str] = set()
    routes: list[RouteFragment] = []
    for index, route in enumerate(suite.route_fragments, start=1):
        original_route_id = route.route_id.strip()
        route_id = original_route_id or route_id_for(suite_id, route.instruction, index)
        while route_id in seen_routes:
            route_id = route_id_for(suite_id, f"{route.instruction}\n{len(seen_routes)}", index)
        seen_routes.add(route_id)
        depends_on_route = route_aliases.get(route.depends_on_route.strip(), route.depends_on_route)
        if not depends_on_route and routes and _route_implies_previous_context(route):
            depends_on_route = routes[-1].route_id
        for alias in (original_route_id, route.route_id, route.title, route.end):
            _add_alias(route_aliases, alias, route_id)
        routes.append(route.model_copy(update={"route_id": route_id, "depends_on_route": depends_on_route}))

    seen: set[str] = set()
    draft_aliases: dict[str, str] = {}
    draft_records: list[tuple[TestCaseDraft, list[str]]] = []
    for index, draft in enumerate(suite.drafts, start=1):
        original_draft_id = draft.draft_id.strip()
        draft_id = original_draft_id or draft_id_for(suite_id, draft.instruction, index)
        while draft_id in seen:
            draft_id = draft_id_for(suite_id, f"{draft.instruction}\n{len(seen)}", index)
        seen.add(draft_id)
        draft_with_id = draft.model_copy(update={"draft_id": draft_id})
        for alias in (original_draft_id, draft.draft_id, draft.title, draft.instruction):
            _add_alias(draft_aliases, alias, draft_id)
        draft_records.append((draft_with_id, list(draft.depends_on_drafts)))

    drafts: list[TestCaseDraft] = []
    previous_drafts: list[TestCaseDraft] = []
    for draft, dependency_refs in draft_records:
        depends_on_route = route_aliases.get(draft.depends_on_route.strip(), draft.depends_on_route)
        if not depends_on_route:
            depends_on_route = _infer_draft_route_dependency(draft, routes)
        resolved_dependencies: list[str] = []
        for dependency_ref in dependency_refs:
            cleaned = dependency_ref.strip()
            if not cleaned:
                continue
            resolved = (
                draft_aliases.get(cleaned)
                or draft_aliases.get(_normalized_alias(cleaned))
                or cleaned
            )
            if resolved != draft.draft_id and resolved not in resolved_dependencies:
                resolved_dependencies.append(resolved)
        if not resolved_dependencies:
            resolved_dependencies = _infer_draft_dependencies(draft, previous_drafts)
        preconditions = _augment_draft_preconditions(
            draft,
            depends_on_route=depends_on_route,
            depends_on_drafts=resolved_dependencies,
            routes=routes,
            previous_drafts=previous_drafts,
        )
        draft_updates = {
            "depends_on_route": depends_on_route,
            "depends_on_drafts": resolved_dependencies,
            "preconditions": preconditions,
        }
        if draft.status == "runner_passed" and draft.covered_by_route and not draft.verified_case_id:
            draft_updates["status"] = ROUTE_COVERED_STATUS
        updated_draft = draft.model_copy(update=draft_updates)
        drafts.append(updated_draft)
        previous_drafts.append(updated_draft)
    routes, drafts = _assign_execution_order(routes, drafts)
    return suite.model_copy(update={"suite_id": suite_id, "route_fragments": routes, "drafts": drafts})


def save_suite_draft(
    suite: TestSuiteDraft,
    *,
    llm_provider: str = "",
    llm_model: str = "",
) -> TestSuiteDraft:
    now = datetime.now().isoformat(timespec="seconds")
    existing = load_suite_by_id(suite.suite_id) if suite.suite_id else None
    created_at = suite.created_at or (existing.created_at if existing else now)
    enriched = assign_draft_ids(
        suite.model_copy(
            update={
                "llm_provider": llm_provider or suite.llm_provider,
                "llm_model": llm_model or suite.llm_model,
                "created_at": created_at,
                "updated_at": now,
            }
        )
    )
    suite_dir_for(enriched.suite_id).mkdir(parents=True, exist_ok=True)
    suite_path_for(enriched.suite_id).write_text(
        enriched.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )
    return enriched


def update_draft_status(
    *,
    suite_id: str,
    draft_id: str,
    status: str,
    verified_case_id: str = "",
    runner_run_dir: str = "",
    last_error: str = "",
    plan_markdown: str | None = None,
    action_dsl: str | None = None,
    generated_code: str | None = None,
    generated_code_origin: str | None = None,
) -> TestSuiteDraft | None:
    suite = load_suite_by_id(suite_id)
    if not suite:
        return None

    now = datetime.now().isoformat(timespec="seconds")
    updated_drafts: list[TestCaseDraft] = []
    changed = False
    for draft in suite.drafts:
        if draft.draft_id != draft_id:
            updated_drafts.append(draft)
            continue

        related_verified_case_ids = list(draft.related_verified_case_ids)
        if verified_case_id and verified_case_id not in related_verified_case_ids:
            related_verified_case_ids.append(verified_case_id)

        payload = draft.model_dump()
        payload.update(
            {
                "status": status,
                "last_updated_at": now,
                "last_error": last_error,
                "related_verified_case_ids": related_verified_case_ids,
            }
        )
        if verified_case_id:
            payload["verified_case_id"] = verified_case_id
        if runner_run_dir:
            payload["runner_run_dir"] = runner_run_dir
        if plan_markdown is not None:
            payload["plan_markdown"] = plan_markdown
        if action_dsl is not None:
            payload["action_dsl"] = action_dsl
        if generated_code is not None:
            payload["generated_code"] = generated_code
        if generated_code_origin is not None:
            payload["generated_code_origin"] = generated_code_origin
        updated_drafts.append(TestCaseDraft.model_validate(payload))
        changed = True

    if not changed:
        return suite

    saved = save_suite_draft(
        suite.model_copy(update={"drafts": updated_drafts}),
        llm_provider=suite.llm_provider,
        llm_model=suite.llm_model,
    )
    return saved


def update_route_fragment(
    *,
    suite_id: str,
    route_id: str,
    status: str,
    plan_markdown: str | None = None,
    action_dsl: str | None = None,
    generated_code: str | None = None,
    generated_code_origin: str | None = None,
    storage_state: str | None = None,
    runner_run_dir: str = "",
    last_error: str = "",
) -> TestSuiteDraft | None:
    suite = load_suite_by_id(suite_id)
    if not suite:
        return None

    now = datetime.now().isoformat(timespec="seconds")
    updated_routes: list[RouteFragment] = []
    changed = False
    for route in suite.route_fragments:
        if route.route_id != route_id:
            updated_routes.append(route)
            continue

        payload = route.model_dump()
        payload.update(
            {
                "status": status,
                "last_updated_at": now,
                "last_error": last_error,
            }
        )
        if plan_markdown is not None:
            payload["plan_markdown"] = plan_markdown
        if action_dsl is not None:
            payload["action_dsl"] = action_dsl
        if generated_code is not None:
            payload["generated_code"] = generated_code
        if generated_code_origin is not None:
            payload["generated_code_origin"] = generated_code_origin
        if storage_state is not None:
            payload["storage_state"] = storage_state
        if runner_run_dir:
            payload["runner_run_dir"] = runner_run_dir
        updated_routes.append(RouteFragment.model_validate(payload))
        changed = True

    if not changed:
        return suite

    saved = save_suite_draft(
        suite.model_copy(update={"route_fragments": updated_routes}),
        llm_provider=suite.llm_provider,
        llm_model=suite.llm_model,
    )
    return saved


ROUTE_COVERAGE_DONE_STATUSES = {"runner_passed", *VERIFIED_STATUSES}
ROUTE_COVERAGE_BLOCKERS = (
    "modal",
    "dialog",
    "drawer",
    "row",
    "table",
    "dropdown",
    "popup",
    "list",
    "detail",
    "record",
    "purchase",
    "buy",
    "refund",
    "cancel",
    "submit",
    "payment",
    "issue",
    "\u5217\u8868",
    "\u5217\u8868\u9879",
    "\u8be6\u60c5",
    "\u67e5\u770b",
    "\u5e8f\u53f7",
    "\u5f39\u7a97",
    "\u5bf9\u8bdd\u6846",
    "\u62bd\u5c49",
    "\u4e0b\u62c9",
    "\u83dc\u5355",
    "\u6309\u94ae",
    "\u8d2d\u7968",
    "\u51fa\u7968",
    "\u9000\u7968",
    "\u9000\u6b3e",
    "\u53d6\u6d88",
    "\u63d0\u4ea4",
    "\u652f\u4ed8",
)
ROUTE_COVERAGE_CHECKPOINT_MARKERS = (
    "login",
    "open",
    "enter",
    "load",
    "loaded",
    "layout",
    "visible",
    "access",
    "navigation",
    "entry",
    "page",
    "title",
    "\u767b\u5f55",
    "\u6253\u5f00",
    "\u8fdb\u5165",
    "\u8df3\u8f6c",
    "\u52a0\u8f7d",
    "\u53ef\u89c1",
    "\u53ef\u8bbf\u95ee",
    "\u5bfc\u822a",
    "\u5165\u53e3",
    "\u9875\u9762",
    "\u5e03\u5c40",
    "\u9996\u9875",
    "\u6807\u9898",
    "\u9a8c\u8bc1",
)


def _coverage_text(*parts: object) -> str:
    text = "\n".join(str(part or "") for part in parts)
    return re.sub(r"\s+", "", text).lower()


def _has_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker.lower() in text for marker in markers)


def _route_lookup(suite: TestSuiteDraft) -> dict[str, RouteFragment]:
    return {route.route_id: route for route in suite.route_fragments if route.route_id}


def _route_chain_for(suite: TestSuiteDraft, route_id: str) -> list[RouteFragment]:
    routes = _route_lookup(suite)
    chain: list[RouteFragment] = []
    seen: set[str] = set()
    current_id = route_id
    while current_id and current_id not in seen:
        seen.add(current_id)
        route = routes.get(current_id)
        if not route:
            break
        chain.append(route)
        current_id = route.depends_on_route
    return list(reversed(chain))


def _route_phrases(route: RouteFragment) -> list[str]:
    phrases = [
        route.title,
        route.end,
        route.checkpoint.url_hint,
        route.checkpoint.notes,
        *route.checkpoint.visible_texts,
    ]
    return [
        _coverage_text(phrase)
        for phrase in phrases
        if len(_coverage_text(phrase)) >= 2
    ]


def _route_covers_draft(route: RouteFragment, draft: TestCaseDraft) -> bool:
    target_text = _coverage_text(draft.title, draft.instruction)
    full_text = _coverage_text(
        draft.title,
        draft.instruction,
        draft.starts_from,
        "\n".join(draft.preconditions),
        "\n".join(draft.success_criteria),
    )
    if _has_any(target_text, ROUTE_COVERAGE_BLOCKERS):
        return False
    if not _has_any(full_text, ROUTE_COVERAGE_CHECKPOINT_MARKERS):
        return False

    route_end = _coverage_text(route.end)
    draft_start = _coverage_text(draft.starts_from, "\n".join(draft.preconditions))
    if route_end and draft_start and (route_end in draft_start or draft_start in route_end):
        return True

    phrase_hits = sum(1 for phrase in _route_phrases(route) if phrase and phrase in full_text)
    return phrase_hits >= 1


def route_covers_draft(route: RouteFragment, draft: TestCaseDraft) -> bool:
    return _route_covers_draft(route, draft)


def _mark_covered_drafts_for_routes(
    suite: TestSuiteDraft,
    *,
    route_ids: list[str],
    fallback_runner_run_dir: str = "",
) -> tuple[TestSuiteDraft, list[str]]:
    if not route_ids:
        return suite, []

    route_chains = [_route_chain_for(suite, route_id) for route_id in route_ids]
    route_chains = [chain for chain in route_chains if chain]
    route_chains.sort(key=len, reverse=True)
    if not route_chains:
        return suite, []

    now = datetime.now().isoformat(timespec="seconds")
    covered_ids: list[str] = []
    updated_drafts: list[TestCaseDraft] = []
    for draft in suite.drafts:
        recalibrate_existing_route_coverage = draft.status == ROUTE_COVERED_STATUS and bool(draft.covered_by_route)
        if draft.status in ROUTE_COVERAGE_DONE_STATUSES:
            updated_drafts.append(draft)
            continue
        if draft.status in {"failed", "rejected"}:
            updated_drafts.append(draft)
            continue

        covering_route: RouteFragment | None = None
        for route_chain in route_chains:
            covering_route = next((route for route in reversed(route_chain) if _route_covers_draft(route, draft)), None)
            if covering_route:
                break
        if not covering_route:
            updated_drafts.append(draft)
            continue
        if recalibrate_existing_route_coverage and draft.covered_by_route == covering_route.route_id:
            updated_drafts.append(draft)
            continue

        payload = draft.model_dump()
        payload.update(
            {
                "status": ROUTE_COVERED_STATUS,
                "covered_by_route": covering_route.route_id,
                "runner_run_dir": covering_route.runner_run_dir or fallback_runner_run_dir,
                "last_error": "",
                "last_updated_at": now,
            }
        )
        updated_drafts.append(TestCaseDraft.model_validate(payload))
        covered_ids.append(draft.draft_id)

    if not covered_ids:
        return suite, []
    return suite.model_copy(update={"drafts": updated_drafts}), covered_ids


def mark_route_covered_drafts(
    *,
    suite_id: str,
    route_id: str,
    runner_run_dir: str = "",
) -> tuple[TestSuiteDraft | None, list[str]]:
    """Mark checkpoint-style drafts covered by a passed shared route."""

    suite = load_suite_by_id(suite_id)
    if not suite:
        return None, []

    updated_suite, covered_ids = _mark_covered_drafts_for_routes(
        suite,
        route_ids=[route_id],
        fallback_runner_run_dir=runner_run_dir,
    )
    if not covered_ids:
        return suite, []

    saved = save_suite_draft(
        updated_suite,
        llm_provider=suite.llm_provider,
        llm_model=suite.llm_model,
    )
    return saved, covered_ids


def mark_passed_route_covered_drafts(*, suite_id: str) -> tuple[TestSuiteDraft | None, list[str]]:
    """Refresh route coverage for all already-passed routes in a suite."""

    suite = load_suite_by_id(suite_id)
    if not suite:
        return None, []

    passed_route_ids = [
        route.route_id
        for route in suite.route_fragments
        if route.route_id and route.status in ROUTE_COVERAGE_DONE_STATUSES
    ]
    updated_suite, covered_ids = _mark_covered_drafts_for_routes(suite, route_ids=passed_route_ids)
    if not covered_ids:
        return suite, []

    saved = save_suite_draft(
        updated_suite,
        llm_provider=suite.llm_provider,
        llm_model=suite.llm_model,
    )
    return saved, covered_ids


def load_suite_by_id(suite_id: str) -> TestSuiteDraft | None:
    if not suite_id.startswith("suite_"):
        return None
    path = suite_path_for(suite_id)
    if not path.is_file():
        return None
    try:
        return assign_draft_ids(TestSuiteDraft.model_validate_json(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def load_suite_draft(initial_url: str | None, source_requirement: str) -> TestSuiteDraft | None:
    return load_suite_by_id(suite_id_for(initial_url, source_requirement))


def list_suite_drafts(*, initial_url: str | None = None, limit: int = 20) -> list[TestSuiteDraft]:
    if not CASE_DRAFTS_DIR.exists():
        return []
    target_url = normalize_url(initial_url)
    suites: list[TestSuiteDraft] = []
    for path in CASE_DRAFTS_DIR.glob("suite_*/suite.json"):
        suite = load_suite_by_id(path.parent.name)
        if not suite:
            continue
        if target_url and normalize_url(suite.initial_url) != target_url:
            continue
        suites.append(suite)
    return sorted(suites, key=lambda item: item.updated_at or "", reverse=True)[:limit]


def suite_summary_rows(suites: Iterable[TestSuiteDraft]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for suite in suites:
        priorities = ", ".join(sorted({draft.priority for draft in suite.drafts})) or "-"
        risky = sum(1 for draft in suite.drafts if draft.risk_level != "readonly")
        approved = sum(1 for draft in suite.drafts if draft.status in APPROVED_OR_LATER_STATUSES)
        runner_passed = sum(1 for draft in suite.drafts if draft.status in {"runner_passed", *VERIFIED_STATUSES})
        route_covered = sum(1 for draft in suite.drafts if draft.status == ROUTE_COVERED_STATUS)
        verified = sum(1 for draft in suite.drafts if draft.status in VERIFIED_STATUSES)
        failed = sum(1 for draft in suite.drafts if draft.status == "failed")
        rows.append(
            {
                "套件 ID": suite.suite_id,
                "更新时间": suite.updated_at or "",
                "共享路径数": str(len(suite.route_fragments)),
                "草案数": str(len(suite.drafts)),
                "验证进度": f"{verified}/{len(suite.drafts)} 已验证",
                "已批准": str(approved),
                "Runner 通过": str(runner_passed),
                "路径覆盖": str(route_covered),
                "失败": str(failed),
                "优先级": priorities,
                "风险用例数": str(risky),
                "原始需求": redact_sensitive_text(suite.source_requirement)[:180],
            }
        )
    return rows
