"""Layered, deterministic Healer strategy selection and safe DSL repairs."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .action_models import (
    ActionPlan,
    BusinessKeyRowMatch,
    CaptureOrderNumber,
    ColumnValueRowMatch,
    ClickSidebarItem,
    ClickTableRowAction,
    ClickText,
    ExpandSidebarGroup,
    ExpectAnyTextVisible,
    ExpectModalOpen,
    ExpectPageOrPanelContains,
    ExpectTextVisible,
    ExpectUrlContains,
    MultiColumnRowMatch,
    PositionRowMatch,
    Search,
    SearchAndSelect,
)
from .runner_diagnostics import extract_structured_diagnostics
from .detail_contract import (
    extract_detail_assertion_evidence,
    normalize_detail_presentation_actions,
)
from .healing import build_structured_action_patch
from .schemas import (
    DslPatch,
    HealingInput,
    HealingPatch,
    HelperArgsPatch,
    RunnerFailureDiagnostic,
    TsPatch,
)


REPAIR_LAYER_ORDER = (
    "dsl_parameters",
    "helper_parameters",
    "verified_alias_or_capability",
    "local_typescript",
    "large_typescript_rewrite",
)


@dataclass(frozen=True)
class RepairStrategy:
    failure_type: str
    layers: tuple[str, ...]
    instructions: tuple[str, ...]
    allow_large_rewrite: bool = False


@dataclass(frozen=True)
class RepairProgress:
    """Case-local progress for the *current* Runner failure evidence.

    Repair history may contain unrelated failures from earlier candidates.  A
    layer is considered exhausted only when an executed repair produced the
    current failure fingerprint again.  This lets changed Runner evidence
    restart at the cheapest safe layer while preventing an unchanged failure
    from receiving the same repair a second time.
    """

    failure_fingerprint: str
    failed_layers: tuple[str, ...]
    failed_attempts: tuple[int, ...]
    failed_patch_fingerprints: tuple[str, ...]
    minimum_layer: str
    at_rewrite_ceiling: bool = False


_LAYER_ALIASES = {
    "dsl": "dsl_parameters",
    "dsl_patch": "dsl_parameters",
    "dsl_parameters": "dsl_parameters",
    "helper": "helper_parameters",
    "helper_args": "helper_parameters",
    "helper_args_patch": "helper_parameters",
    "helper_parameters": "helper_parameters",
    "locator": "verified_alias_or_capability",
    "alias": "verified_alias_or_capability",
    "capability": "verified_alias_or_capability",
    "verified_alias_or_capability": "verified_alias_or_capability",
    "interaction": "local_typescript",
    "local_ts_patch": "local_typescript",
    "local_typescript": "local_typescript",
    "full_spec_regeneration": "large_typescript_rewrite",
    "large_typescript_rewrite": "large_typescript_rewrite",
}


def normalize_repair_layer(
    strategy: str,
    patches: tuple[HealingPatch, ...] | list[HealingPatch] = (),
) -> str:
    """Map historical free-form strategy names to the generic repair ladder."""

    normalized = re.sub(r"[^a-z0-9]+", "_", str(strategy or "").strip().lower()).strip("_")
    if normalized in _LAYER_ALIASES:
        return _LAYER_ALIASES[normalized]
    for marker, layer in _LAYER_ALIASES.items():
        if marker and marker in normalized:
            return layer
    if any(isinstance(patch, TsPatch) for patch in patches):
        return "local_typescript"
    if any(isinstance(patch, HelperArgsPatch) for patch in patches):
        return "helper_parameters"
    if any(isinstance(patch, DslPatch) for patch in patches):
        return "dsl_parameters"
    return "dsl_parameters"


def repair_layer_for_patches(patches: list[HealingPatch]) -> str:
    """Identify the cheapest executable layer represented by structured patches."""

    if any(isinstance(patch, TsPatch) for patch in patches):
        return "local_typescript"
    if any(isinstance(patch, HelperArgsPatch) for patch in patches):
        return "helper_parameters"
    return "dsl_parameters"


def next_repair_layer(layer: str) -> str:
    normalized = normalize_repair_layer(layer)
    index = REPAIR_LAYER_ORDER.index(normalized)
    return REPAIR_LAYER_ORDER[min(index + 1, len(REPAIR_LAYER_ORDER) - 1)]


def repair_layer_allowed(progress: RepairProgress, layer: str) -> bool:
    return REPAIR_LAYER_ORDER.index(normalize_repair_layer(layer)) >= REPAIR_LAYER_ORDER.index(
        progress.minimum_layer
    )


def repair_progress_from_history(healing_input: HealingInput | None) -> RepairProgress:
    """Derive the next minimum repair layer from verified Runner outcomes."""

    if healing_input is None:
        return RepairProgress(
            failure_fingerprint="",
            failed_layers=(),
            failed_attempts=(),
            failed_patch_fingerprints=(),
            minimum_layer=REPAIR_LAYER_ORDER[0],
        )
    current = healing_input.failure.fingerprint
    matching = [
        attempt
        for attempt in healing_input.repair_history
        if attempt.runner_success is False
        and current
        and current in {attempt.failure_fingerprint, attempt.result_fingerprint}
    ]
    failed_layers: list[str] = []
    failed_patch_fingerprints: list[str] = []
    for attempt in matching:
        layer = normalize_repair_layer(attempt.strategy, attempt.patches)
        if layer not in failed_layers:
            failed_layers.append(layer)
        if attempt.patch_fingerprint and attempt.patch_fingerprint not in failed_patch_fingerprints:
            failed_patch_fingerprints.append(attempt.patch_fingerprint)
    if failed_layers:
        highest = max(REPAIR_LAYER_ORDER.index(layer) for layer in failed_layers)
        minimum_index = min(highest + 1, len(REPAIR_LAYER_ORDER) - 1)
    else:
        minimum_index = 0
    return RepairProgress(
        failure_fingerprint=current,
        failed_layers=tuple(failed_layers),
        failed_attempts=tuple(attempt.attempt for attempt in matching),
        failed_patch_fingerprints=tuple(failed_patch_fingerprints),
        minimum_layer=REPAIR_LAYER_ORDER[minimum_index],
        at_rewrite_ceiling=bool(failed_layers and minimum_index == len(REPAIR_LAYER_ORDER) - 1),
    )


def repair_progress_hints(progress: RepairProgress) -> list[str]:
    """Render compact, high-priority instructions that survive prompt compaction."""

    if not progress.failed_attempts:
        return [
            "Repair progress: no prior executed repair reproduced this exact failure evidence; start at the cheapest evidence-backed layer."
        ]
    layers = ", ".join(progress.failed_layers)
    attempts = ", ".join(str(value) for value in progress.failed_attempts)
    return [
        f"Failed repair history: executed attempts {attempts} reproduced the current failure after layers: {layers}.",
        f"Repair escalation requirement: the next proposal must use at least `{progress.minimum_layer}` and must produce a new executable strategy delta.",
        "Failed repair prohibition: do not repeat an earlier patch fingerprint, locator/helper arguments, assertion-only workaround, or behavior-equivalent candidate.",
    ]


def failure_requires_behavior_delta(failure_type: str) -> bool:
    """Return whether assertion-only edits cannot address this generic failure."""

    normalized = str(failure_type or "").strip().upper()
    return normalized.startswith(("LOCATOR_", "TABLE_")) or normalized in {
        "TEXT_ALIAS_MISMATCH",
        "PORTAL_SELECTION_REQUIRED",
        "AUTH_STATE_NOT_READY",
        "NAVIGATION_NOT_COMPLETED",
        "PRECONDITION_NOT_MET",
    }


_STRATEGIES: dict[str, RepairStrategy] = {
    "LOCATOR_HIDDEN": RepairStrategy(
        "LOCATOR_HIDDEN",
        REPAIR_LAYER_ORDER,
        (
            "Filter hidden candidates before selection.",
            "Add sidebar/row scope, preferred role, and exact accessible name.",
            "Do not use first/last/nth as the repair.",
        ),
    ),
    "LOCATOR_WRONG_CANDIDATE": RepairStrategy(
        "LOCATOR_WRONG_CANDIDATE",
        REPAIR_LAYER_ORDER,
        (
            "Repair the semantic target and helper scope before changing TypeScript.",
            "Use the best visible exact role candidate from Runner evidence.",
        ),
    ),
    "LOCATOR_AMBIGUOUS": RepairStrategy(
        "LOCATOR_AMBIGUOUS",
        REPAIR_LAYER_ORDER,
        (
            "Add scope, role, exact name, parent container, or target business row.",
            "If candidates remain equivalent, keep the failure explicit instead of silently selecting one.",
        ),
    ),
    "TEXT_ALIAS_MISMATCH": RepairStrategy(
        "TEXT_ALIAS_MISMATCH",
        REPAIR_LAYER_ORDER,
        (
            "Repair the DSL semantic action and accepted names inside the target row.",
            "Confirm a unique visible alias before clicking.",
        ),
    ),
    "TABLE_ROW_NOT_FOUND": RepairStrategy(
        "TABLE_ROW_NOT_FOUND",
        REPAIR_LAYER_ORDER,
        (
            "Check Run Context before changing the locator.",
            "Use the captured stable business key, then inspect pagination and sorting.",
            "Never fall back to a fixed row/serial for a dynamic object.",
        ),
    ),
    "TABLE_COLUMN_NOT_FOUND": RepairStrategy(
        "TABLE_COLUMN_NOT_FOUND",
        REPAIR_LAYER_ORDER,
        (
            "Repair the structured RowMatch column from Runner-observed visible table headers.",
            "Preserve the business value and operator; do not fall back to whole-row contains or DOM order.",
        ),
    ),
    "BUSINESS_CONTEXT_MISSING": RepairStrategy(
        "BUSINESS_CONTEXT_MISSING",
        REPAIR_LAYER_ORDER,
        (
            "Re-explore a concrete source for the required field: current list/table/read-only detail, network-response, page-result, table-delta, receipt, or explicit DOM.",
            "Preserve field, exact non-empty value, source, and evidence for any number, ID, name, code, or other business value.",
            "Do not invent, hardcode, read an ordinary business value from an environment variable, accept an empty fallback, or delete a context that a later action consumes. Return TEST_DATA_REQUIRED when no source exists.",
        ),
    ),
    "POSTCONDITION_FAILED": RepairStrategy(
        "POSTCONDITION_FAILED",
        REPAIR_LAYER_ORDER,
        (
            "Confirm the click occurred, then repair the observed URL/page/panel/business-state postcondition.",
            "Do not remove the assertion or use a fixed sleep as the primary repair.",
        ),
    ),
    "PORTAL_SELECTION_REQUIRED": RepairStrategy(
        "PORTAL_SELECTION_REQUIRED",
        REPAIR_LAYER_ORDER,
        (
            "Restore the explicit Planner/DSL portal selection before the failed business action.",
            "Do not guess between visible portals and do not weaken the failed locator.",
            "Replay the original failed action after the target workbench is ready.",
        ),
    ),
    "AUTH_STATE_NOT_READY": RepairStrategy(
        "AUTH_STATE_NOT_READY",
        REPAIR_LAYER_ORDER,
        (
            "Use supported runtime credentials to restore authentication, then continue through any explicit portal selection.",
            "Return a human blocker only for invalid credentials, account lock, CAPTCHA/MFA, or permission denial.",
        ),
    ),
    "NAVIGATION_NOT_COMPLETED": RepairStrategy(
        "NAVIGATION_NOT_COMPLETED",
        REPAIR_LAYER_ORDER,
        (
            "Replay only the safe navigation prefix and wait for the required workbench surface.",
            "Keep the original business action and its semantic target unchanged.",
        ),
    ),
    "PRECONDITION_NOT_MET": RepairStrategy(
        "PRECONDITION_NOT_MET",
        REPAIR_LAYER_ORDER,
        (
            "Re-explore the actual activePage and repair the current search, menu, table, or workbench precondition before retrying the failed action.",
            "Replay an earlier recovery prefix only when authentication/portal recovery occurred or its first step is visibly available on the current recovery root; never restart a workbench search from a deep business route.",
            "Do not select an arbitrary textbox, first element, or fixed DOM position.",
        ),
    ),
}


def select_repair_strategy(failure_context: str) -> RepairStrategy:
    diagnostics = extract_structured_diagnostics(failure_context)
    failure_type = diagnostics[0].failure_type if diagnostics else "UNKNOWN"
    return _strategy_for_failure_type(failure_type)


def _strategy_for_failure_type(failure_type: str) -> RepairStrategy:
    return _STRATEGIES.get(
        failure_type,
        RepairStrategy(
            failure_type,
            REPAIR_LAYER_ORDER,
            (
                "Inspect the first concrete failure and preserve the approved business intent.",
                "Try DSL and helper parameter repair before local TypeScript changes.",
            ),
        ),
    )


def repair_action_plan_from_failure(
    action_plan: ActionPlan,
    failure_context: str,
) -> tuple[ActionPlan, RepairStrategy, list[str]]:
    """Apply only evidence-backed, semantics-preserving DSL parameter repairs."""

    repaired, strategy, changes, _ = repair_action_plan_with_patches(
        action_plan,
        failure_context,
    )
    return repaired, strategy, changes


def repair_action_plan_with_patches(
    action_plan: ActionPlan,
    failure_context: str,
    *,
    failure_fingerprint: str = "",
    action_index: int | None = None,
    healing_input: HealingInput | None = None,
) -> tuple[ActionPlan, RepairStrategy, list[str], list[HealingPatch]]:
    """Repair one failed DSL action and emit its case-local structured patch."""

    diagnostics = extract_structured_diagnostics(failure_context)
    if not diagnostics and healing_input is not None:
        diagnostics = [
            RunnerFailureDiagnostic(
                failure_type=healing_input.failure.type,
                failure_stage=healing_input.failure.stage,
                message=healing_input.failure.message,
                candidates=list(healing_input.failure.candidates),
                current_url=healing_input.active_page.url,
                page_title=healing_input.active_page.title,
                screenshot_path=healing_input.active_page.screenshot_path,
                page_snapshot_path=healing_input.active_page.snapshot_path,
            )
        ]
    strategy = _strategy_for_failure_type(diagnostics[0].failure_type if diagnostics else "UNKNOWN")
    if not diagnostics:
        return action_plan, strategy, [], []
    if healing_input is not None and (action_index is None or action_index < 0):
        return action_plan, strategy, [], []

    diagnostic = diagnostics[0]
    repaired_steps: list[object] = []
    changes: list[str] = []
    patches: list[HealingPatch] = []
    fingerprint = failure_fingerprint or hashlib.sha256(
        f"{diagnostic.failure_type}:{diagnostic.failure_stage}:{diagnostic.message}".encode(
            "utf-8",
            errors="replace",
        )
    ).hexdigest()[:24]
    for index, step in enumerate(action_plan.steps):
        if action_index is not None and action_index >= 0 and index != action_index:
            repaired_steps.append(step)
            continue
        if (
            diagnostic.failure_type == "BUSINESS_CONTEXT_MISSING"
            and diagnostic.failure_stage == "capture_order_number"
            and isinstance(step, CaptureOrderNumber)
            and not any(
                _step_uses_context_key(candidate, step.context_key)
                for candidate in action_plan.steps[index + 1 :]
            )
        ):
            changes.append(
                "Removed the failed orphaned order-number capture because no later DSL action consumes its Run Context value."
            )
            patches.append(
                DslPatch(
                    failureFingerprint=fingerprint,
                    actionIndex=index,
                    changes={"removeAction": "capture_order_number", "contextKey": step.context_key},
                    reason=changes[-1],
                    expectedEffect="Continue the requested business flow without requiring an unrequested order-number source.",
                )
            )
            continue
        before = step.model_dump(mode="json", by_alias=True, exclude_none=True)
        change_count = len(changes)
        repaired = _repair_step(
            step,
            diagnostic,
            changes,
            action_plan=action_plan,
            healing_input=healing_input,
            action_index=index,
        )
        repaired_steps.append(repaired)
        if repaired != step:
            after = repaired.model_dump(mode="json", by_alias=True, exclude_none=True)
            reason = " ".join(changes[change_count:]) or strategy.instructions[0]
            patches.append(
                build_structured_action_patch(
                    original_step=before,
                    repaired_step=after,
                    action_index=index,
                    failure_fingerprint=fingerprint,
                    reason=reason,
                )
            )

    if not changes:
        return action_plan, strategy, [], []
    repaired_plan = ActionPlan(
        steps=repaired_steps,
        notes=[
            *action_plan.notes,
            f"Healer layered repair ({strategy.failure_type}) changed DSL/helper parameters before TypeScript.",
            *changes,
        ],
    )
    if (
        diagnostic.failure_type == "POSTCONDITION_FAILED"
        and healing_input is not None
        and _active_page_is_detail_view(healing_input)
    ):
        detail_evidence = extract_detail_assertion_evidence(
            observed_url=healing_input.active_page.url,
            observed_title=healing_input.active_page.title,
            observed_snapshot=healing_input.active_page.accessibility_snapshot,
        )
        normalized_plan, presentation_changed = normalize_detail_presentation_actions(
            repaired_plan,
            plan_text=healing_input.requirement.raw_text,
            observed_detail_url=detail_evidence.observed_url,
            observed_detail_title=detail_evidence.title,
            observed_detail_body=detail_evidence.body_texts,
        )
        if presentation_changed:
            repaired_plan = normalized_plan
            reason = (
                "Runner observed a full detail page/tab, so modal-only verification and close steps were normalized "
                "to page/panel verification and returnFromDetail."
            )
            changes.append(reason)
            patches.append(
                DslPatch(
                    failureFingerprint=fingerprint,
                    actionIndex=max(action_index if action_index is not None else 0, 0),
                    changes={
                        "detailPresentation": "shape-agnostic",
                        "returnStrategy": "returnFromDetail",
                    },
                    reason=reason,
                    expectedEffect=(
                        "Verify the same detail business content across page, tab, dialog, or drawer presentations "
                        "and leave it through the matching shape-aware path."
                    ),
                )
            )
    return repaired_plan, strategy, changes, patches


def _step_uses_context_key(step: object, context_key: str) -> bool:
    if isinstance(step, Search):
        return step.value_from_context == context_key
    if isinstance(step, ClickTableRowAction):
        row_match = step.row_match
        values: list[str | None] = [step.row_text_from_context, *step.postcondition_from_context]
        if isinstance(row_match, (BusinessKeyRowMatch, ColumnValueRowMatch)):
            values.append(row_match.value_from_context)
        elif isinstance(row_match, MultiColumnRowMatch):
            values.extend(condition.value_from_context for condition in row_match.conditions)
        return context_key in values
    return False


def strategy_hints(failure_context: str) -> list[str]:
    strategy = select_repair_strategy(failure_context)
    return [
        "Repair layer order: " + " -> ".join(strategy.layers) + ".",
        *strategy.instructions,
    ]


def _repair_step(
    step: object,
    diagnostic: RunnerFailureDiagnostic,
    changes: list[str],
    *,
    action_plan: ActionPlan | None = None,
    healing_input: HealingInput | None = None,
    action_index: int = -1,
) -> object:
    failure_type = diagnostic.failure_type
    if (
        failure_type == "POSTCONDITION_FAILED"
        and isinstance(step, (ExpectTextVisible, ExpectAnyTextVisible, ExpectPageOrPanelContains))
        and healing_input is not None
        and action_plan is not None
    ):
        original_texts = _assertion_texts(step)
        if isinstance(step, ExpectPageOrPanelContains) and len(original_texts) != 1:
            original_texts = []
        downstream_texts = _observed_downstream_assertion_texts(
            action_plan,
            action_index=action_index,
            healing_input=healing_input,
        )
        alternatives = list(dict.fromkeys([*original_texts, *downstream_texts]))
        if original_texts and downstream_texts and len(alternatives) > len(original_texts):
            changes.append(
                "Expanded the failed transient page assertion with a later requested target marker already proven "
                "by Runner activePage evidence; the original expectation and final downstream assertion remain present."
            )
            return ExpectAnyTextVisible(
                action="expect_any_text_visible",
                texts=alternatives,
            )
    if (
        failure_type in {"LOCATOR_NOT_FOUND", "NAVIGATION_NOT_COMPLETED", "PRECONDITION_NOT_MET"}
        and isinstance(step, (Search, SearchAndSelect))
        and healing_input is not None
        and healing_input.reexploration.performed
    ):
        search_name = _unique_safe_search_candidate(healing_input)
        if search_name and search_name != step.label:
            changes.append(
                "Replaced the stale search label with the unique non-sensitive search control name observed on activePage."
            )
            return step.model_copy(update={"label": search_name})
    if (
        failure_type == "LOCATOR_NOT_FOUND"
        and isinstance(step, ClickSidebarItem)
        and healing_input is not None
        and not step.expected_url_contains
        and not step.expected_text
        and _unique_clickable_active_page_text(healing_input, step.text)
    ):
        changes.append(
            "Reclassified a failed sidebar-only target as an exact clickable page entry after Runner observed one "
            "unique clickable label on activePage; downstream business assertions remain unchanged."
        )
        return ClickText(
            action="click_text",
            text=step.text,
            scopeText=step.parent_name,
        )
    if (
        failure_type == "LOCATOR_NOT_FOUND"
        and isinstance(step, ExpandSidebarGroup)
        and healing_input is not None
        and healing_input.reexploration.performed
        and healing_input.active_page.page_count > 1
    ):
        target = " ".join(step.text.split()).casefold()
        title = " ".join(healing_input.active_page.title.split()).casefold()
        snapshot = " ".join(healing_input.active_page.accessibility_snapshot.split()).casefold()
        expected_child = " ".join((step.expected_child or "").split()).casefold()
        route_marker = _observed_route_marker(healing_input.active_page.url)
        child_is_already_visible = not expected_child or expected_child in snapshot
        if target and target in title and route_marker and child_is_already_visible:
            changes.append(
                "Replaced a failed attempt to expand the already-open application name with its observed activePage URL postcondition."
            )
            return ExpectUrlContains(action="expect_url_contains", text=route_marker)

    if (
        failure_type == "POSTCONDITION_FAILED"
        and isinstance(step, ExpectModalOpen)
        and healing_input is not None
        and healing_input.reexploration.performed
        and _active_page_is_detail_view(healing_input)
    ):
        detail_marker = "详情" if "详情" in f"{step.title or ''}{healing_input.active_page.title}" else (step.title or "Details")
        changes.append(
            "Replaced a modal-only detail postcondition with shape-agnostic page/panel verification after Runner observed a detail route."
        )
        return ExpectPageOrPanelContains(
            action="expect_page_or_panel_contains",
            texts=[detail_marker],
            timeout=30000,
        )

    if failure_type in {"LOCATOR_HIDDEN", "LOCATOR_WRONG_CANDIDATE", "LOCATOR_AMBIGUOUS"}:
        if isinstance(step, ExpandSidebarGroup):
            updated = step.model_copy(
                update={"preferred_role": "menuitem", "exact": True, "scope": "sidebar"}
            )
            if updated != step:
                changes.append("Constrained expand_sidebar_group to an exact visible menuitem in sidebar scope.")
            return updated
        if isinstance(step, ClickSidebarItem):
            updated = step.model_copy(
                update={"preferred_role": "menuitem", "exact": True, "scope": "sidebar"}
            )
            if updated != step:
                changes.append("Constrained click_sidebar_item to an exact visible menuitem in sidebar scope.")
            return updated

    if failure_type == "TEXT_ALIAS_MISMATCH" and isinstance(step, ClickTableRowAction):
        semantic = step.action_semantic or str(
            diagnostic.semantic_target.get("semantic_action") or ""
        ).strip()
        if semantic == "view-detail" or (step.action_text or "").strip() in {"查看", "详情", "查看详情"}:
            canonical_aliases = [*step.accepted_action_names, "详情", "查看详情", "查看"]
            observed_aliases = _observed_display_aliases(healing_input, canonical_aliases)
            aliases = list(dict.fromkeys([*step.accepted_action_names, *observed_aliases, "详情", "查看详情", "查看"]))
            updated = step.model_copy(
                update={"action_semantic": "view-detail", "accepted_action_names": aliases}
            )
            if updated != step:
                changes.append(
                    "Mapped the row action to view-detail aliases within the target row"
                    + (f" using observed display text: {', '.join(observed_aliases)}." if observed_aliases else ".")
                )
            return updated

    if (
        failure_type
        in {
            "TABLE_ROW_NOT_FOUND",
            "TABLE_COLUMN_NOT_FOUND",
            "LOCATOR_AMBIGUOUS",
            "LOCATOR_WRONG_CANDIDATE",
        }
        and isinstance(step, ClickTableRowAction)
        and healing_input is not None
    ):
        targets = [
            target
            for target in healing_input.requirement.explicit_targets
            if target.action_index in {None, action_index}
        ]
        target = next((item for item in targets if item.target_type == "business-key"), None)
        target = target or next((item for item in targets if item.target_type == "serial"), None)
        target = target or next(
            (
                item
                for item in targets
                if item.target_type == "position" and item.source == "requirement"
            ),
            None,
        )
        row_match = None
        if target and target.target_type == "business-key":
            row_match = BusinessKeyRowMatch(
                type="business-key",
                column=target.column or "订单号",
                operator="equals",
                value=target.value,
            )
        elif target and target.target_type == "serial":
            row_match = ColumnValueRowMatch(
                type="column-value",
                column=target.column or "序号",
                operator="equals",
                value=target.value,
            )
        elif target and target.target_type == "position":
            row_match = PositionRowMatch(type="position", position=int(target.value))
        if row_match is not None and step.row_match != row_match:
            updated = step.model_copy(
                update={
                    "row_match": row_match,
                    "row_text": None,
                    "row_text_from_context": None,
                    "row": None,
                    "serial": None,
                }
            )
            changes.append(
                "Replaced the failed table lookup with the immutable explicit target as a structured RowMatch."
            )
            return updated

    if failure_type == "TABLE_ROW_NOT_FOUND" and isinstance(step, ClickTableRowAction):
        order_number = str(diagnostic.run_context.get("createdOrderNumber") or "").strip()
        if order_number and not (
            isinstance(step.row_match, BusinessKeyRowMatch)
            and step.row_match.value_from_context == "createdOrderNumber"
        ):
            updated = step.model_copy(
                update={
                    "row_match": BusinessKeyRowMatch(
                        type="business-key",
                        column="订单号",
                        operator="equals",
                        valueFromContext="createdOrderNumber",
                    ),
                    "row_text": None,
                    "row_text_from_context": None,
                    "row": None,
                    "serial": None,
                }
            )
            changes.append("Replaced unstable table lookup with an exact 订单号 business-key from Run Context.")
            return updated

    return step


def _assertion_texts(step: object) -> list[str]:
    if isinstance(step, ExpectTextVisible):
        return [step.text]
    if isinstance(step, (ExpectAnyTextVisible, ExpectPageOrPanelContains)):
        return [str(value).strip() for value in step.texts if str(value).strip()]
    return []


def _normalized_observation(value: str) -> str:
    return re.sub(r"\s+", "", value or "").casefold()


def _observed_downstream_assertion_texts(
    action_plan: ActionPlan,
    *,
    action_index: int,
    healing_input: HealingInput,
) -> list[str]:
    """Find a later requested text checkpoint that the active page already proves.

    This intentionally does not invent text from the page.  Candidates must
    already exist in a later DSL assertion, and multi-text all-of assertions are
    not weakened into a one-text alternative.
    """

    if action_index < 0:
        return []

    for candidate in action_plan.steps[action_index + 1 :]:
        texts = _assertion_texts(candidate)
        if not texts:
            continue
        if isinstance(candidate, ExpectPageOrPanelContains) and len(texts) != 1:
            continue
        matched = [
            text
            for text in texts
            if len(_normalized_observation(text)) >= 2
            and not _normalized_observation(text).isdigit()
            and _active_page_proves_assertion_text(healing_input, text)
        ]
        if matched:
            return matched
    return []


def _active_page_proves_assertion_text(healing_input: HealingInput, target_text: str) -> bool:
    """Require title evidence or an exact accessibility label, not an incidental sentence."""

    target = _normalized_observation(target_text)
    title = _normalized_observation(healing_input.active_page.title)
    if not target:
        return False
    if target in title:
        return True
    for raw_line in healing_input.active_page.accessibility_snapshot.splitlines():
        line = raw_line.strip()
        candidates = re.findall(r'"([^"\r\n]+)"', line)
        if ":" in line:
            candidates.append(line.rsplit(":", 1)[-1].strip().strip('"'))
        if any(_normalized_observation(candidate) == target for candidate in candidates):
            return True
    return False


def _unique_clickable_active_page_text(healing_input: HealingInput, target_text: str) -> bool:
    """Confirm one exact clickable snapshot label before changing action scope."""

    target = _normalized_observation(target_text)
    if len(target) < 2 or target.isdigit():
        return False
    matches = 0
    for raw_line in healing_input.active_page.accessibility_snapshot.splitlines():
        line = raw_line.strip()
        lower = line.casefold()
        role_clickable = bool(re.match(r"^-\s*(?:button|link)\b", lower))
        if "[cursor=pointer]" not in lower and not role_clickable:
            continue
        candidates = re.findall(r'"([^"\r\n]+)"', line)
        if ":" in line:
            candidates.append(line.rsplit(":", 1)[-1].strip().strip('"'))
        if any(_normalized_observation(candidate) == target for candidate in candidates):
            matches += 1
            if matches > 1:
                return False
    return matches == 1


def _compact_display_text(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _observed_display_aliases(
    healing_input: HealingInput | None,
    expected_aliases: list[str],
) -> list[str]:
    if healing_input is None or not healing_input.reexploration.performed:
        return []
    expected = {_compact_display_text(value) for value in expected_aliases if str(value or "").strip()}
    observed: list[str] = []
    for candidate in healing_input.reexploration.target_candidates:
        if str(candidate.get("role") or "").casefold() not in {"button", "link", "menuitem", "tab"}:
            continue
        if candidate.get("visible") is False:
            continue
        name = str(candidate.get("accessibleName") or candidate.get("text") or "").strip()
        if name and _compact_display_text(name) in expected and name not in observed:
            observed.append(name)
    return observed


def _unique_safe_search_candidate(healing_input: HealingInput) -> str:
    search_semantic = re.compile(r"search|query|keyword|find|lookup|filter|搜索|查询|检索|关键词|筛选", re.I)
    sensitive_semantic = re.compile(
        r"password|passwd|username|account|email|phone|mobile|login|captcha|otp|mfa|"
        r"密码|口令|用户名|用户|账号|帐户|邮箱|手机|登录|登陆|验证码",
        re.I,
    )
    names: list[str] = []
    for candidate in healing_input.reexploration.target_candidates:
        role = str(candidate.get("role") or "").strip().lower()
        name = " ".join(str(candidate.get("accessibleName") or "").split()).strip()
        if role not in {"searchbox", "textbox"} or not name:
            continue
        if not search_semantic.search(name) or sensitive_semantic.search(name):
            continue
        if name.casefold() not in {value.casefold() for value in names}:
            names.append(name)
    return names[0] if len(names) == 1 else ""


def _observed_route_marker(url: str) -> str:
    """Return a case-local route marker from Runner-observed activePage evidence."""

    cleaned = url.strip()
    hash_route = re.search(r"#(?P<route>/[^?#\s]*)", cleaned)
    if hash_route:
        return f"#{hash_route.group('route')}"
    path = re.match(r"^[a-z][a-z0-9+.-]*://[^/]+(?P<path>/[^?#\s]*)", cleaned, re.I)
    if path and path.group("path") not in {"", "/"}:
        return path.group("path")
    return ""


def _active_page_is_detail_view(healing_input: HealingInput) -> bool:
    combined = f"{healing_input.active_page.url}\n{healing_input.active_page.title}".casefold()
    return any(marker in combined for marker in ("/detail", "#/detail", "details", "详情"))
