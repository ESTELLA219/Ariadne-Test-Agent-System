"""Deterministic current-run business-object capture contracts.

Planner exploration is intentionally allowed to stop before a state-changing
action when credentials, permissions, or a transient browser session prevent a
safe live mutation.  In that situation the Generator still needs a way to
express the *current-run* data dependency without falling back to an old row.

This module supplies that small, opt-in contract.  It never invents a business
value: it inserts a capture producer only when the requirement describes a
state-producing action whose result is consumed later, and the runtime helper
must prove the value from a response/receipt before setting Run Context.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from .action_models import (
    ActionPlan,
    AddTodo,
    BusinessKeyRowMatch,
    CaptureOrderNumber,
    ClickTableRowAction,
    ClickMenuItem,
    ClickSidebarItem,
    ClickText,
    ExpectAnyTextVisible,
    ExpectTextVisible,
    FillField,
    FillRichText,
    Search,
    SearchAndSelect,
    SelectOption,
)


RUNTIME_CAPTURE_SOURCE_TYPE = "network-response"
RUNTIME_CAPTURE_SOURCE_REF = "runtime-observed:current-run-create-response"
RUNTIME_CAPTURE_EVIDENCE_REF = "runtime-observed:response-body-order-field"
RUNTIME_CAPTURE_CONTEXT_KEY = "createdOrderNumber"

_DYNAMIC_REFERENCE_PATTERN = re.compile(
    # These are relationship markers, not operation names.  They let a
    # partially generated plan say that a later action refers to the object
    # produced by this run without requiring a particular button label.
    r"createdordernumber|created\s+(?:object|record|entity|item)|newly\s+\w+|"
    r"same\s+(?:run|object|record|entity|item)|current[- ]run|current\s+(?:object|record|entity|item)|this\s+run|"
    r"fresh(?:ly)?\s+\w+|just\s+\w+|"
    # Chinese markers must describe a producer/consumer relationship.  Bare
    # words such as ``本次`` or ``该记录`` also occur in ordinary test-plan
    # boilerplate (for example, ``本次运行上下文`` and ``对该记录点击查看``),
    # so accepting them turns a fixed read-only row into a false current-run
    # dependency.  Keep the marker structural and bounded instead of tying it
    # to a particular button or business label.
    r"本次[^。\n]{0,24}(?:创建|新建|生成|产生|新增|购买|购入|出票|下单)[^。\n]{0,16}(?:对象|记录|订单|资源|条目|票)|"
    r"(?:刚(?:刚)?|新近)(?:创建|新建|生成|产生|新增|购买|购入|出票|下单)[^。\n]{0,16}(?:对象|记录|订单|资源|条目|票)|"
    r"同一(?:个|条)?(?:对象|记录|订单|资源|条目)|"
    r"当前(?:运行|创建|生成)[^。\n]{0,16}(?:对象|记录|订单|资源|条目)|当前(?:对象|记录)",
    flags=re.I,
)
_MUTATION_SEMANTIC_PATTERN = re.compile(
    r"create|created|new|issue|issued|submit|submitted|confirm|confirmed|"
    r"purchase|purchased|buy|bought|checkout|pay|paid|print|refund|return|cancel|"
    r"创建|生成|新建|提交|确认|购买|购入|出票|下单|支付|付款|打印|退票|退款|取消|撤销|"
    r"create-|mutat(?:e|ion)|write|update|delete|remove",
    flags=re.I,
)
_CLICK_ACTION_MUTATION_SEMANTIC_PATTERN = re.compile(
    r"create|created|new|issue|issued|submit|submitted|confirm|confirmed|"
    r"purchase|purchased|buy|bought|checkout|pay|paid|print|refund|"
    r"create-|mutat(?:e|ion)|write|update|delete|remove|finish|complete|done|"
    r"\u521b\u5efa|\u751f\u6210|\u65b0\u5efa|\u63d0\u4ea4|\u786e\u8ba4|\u8d2d\u4e70|\u8d2d\u5165|\u51fa\u7968|\u4e0b\u5355|"
    r"\u652f\u4ed8|\u4ed8\u6b3e|\u6253\u5370|\u9000\u7968|\u9000\u6b3e|\u5220\u9664|\u79fb\u9664|\u66f4\u65b0|"
    r"\u5b8c\u6210|\u5b8c\u6210\u64cd\u4f5c",
    flags=re.I,
)
_ORDER_COLUMN_PATTERN = re.compile(
    r"order|ticket|number|no\.?|id|identifier|key|code|ref|订单|票号|编号|序号|标识|编码|代码|键",
    flags=re.I,
)
def _compact_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _step_values(step: object) -> list[str]:
    if hasattr(step, "model_dump"):
        try:
            payload = step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)
        except Exception:
            payload = {}
    else:
        payload = {}
    values: list[str] = []

    def collect(value: object) -> None:
        if isinstance(value, str):
            text = _compact_text(value)
            if text:
                values.append(text)
        elif isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                collect(child)

    collect(payload)
    return values


def _step_has_context_consumer(step: object) -> bool:
    if isinstance(step, Search):
        return bool(step.value_from_context)
    if not isinstance(step, ClickTableRowAction):
        return False
    if step.row_text_from_context or step.postcondition_from_context:
        return True
    row_match = step.row_match
    if row_match is not None:
        if hasattr(row_match, "value_from_context") and getattr(row_match, "value_from_context", None):
            return True
        if hasattr(row_match, "conditions"):
            return any(
                bool(getattr(condition, "value_from_context", None))
                for condition in getattr(row_match, "conditions", []) or []
            )
    return False


def requires_runtime_capture(instruction: str, steps: Sequence[object], plan_text: str = "") -> bool:
    """Return whether a plan has a current-run create -> consume dependency.

    The data-flow check is preferred over exact button wording.  Natural
    language markers are only a fallback for partially generated plans that do
    not yet contain a context consumer.
    """

    explicit_consumer = any(_step_has_context_consumer(step) for step in steps)
    # A literal position/serial/business-key lookup is an existing-record
    # contract.  It must remain literal even when the surrounding Planner
    # prose contains generic words such as "this run" or "the record".
    # Context-bound consumers are already explicit and are intentionally not
    # covered by this guard.
    if not explicit_consumer and _has_only_fixed_row_consumers(steps):
        return False

    relationship_marker = runtime_capture_relationship_present(instruction, steps, plan_text)
    producer_index = _producer_index(
        steps,
        len(steps),
        allow_success_without_input=relationship_marker or explicit_consumer,
        allow_candidate_without_signal=relationship_marker or explicit_consumer,
    )
    if producer_index is None:
        return False

    # An explicit context consumer is the strongest data-flow signal.  It is
    # generated only when the Planner/Generator has already named the dynamic
    # dependency, so no wording heuristic is needed here.
    if any(_step_has_context_consumer(step) for step in steps[producer_index + 1 :]):
        return _consumer_index(steps, after=producer_index) is not None

    # For a partial plan with static row values, require both a downstream
    # table consumer and a relationship marker.  The marker describes the
    # object relationship (new/current/same run), never a particular UI label.
    consumer_index = _consumer_index(steps, after=producer_index)
    if consumer_index is None:
        return False
    return relationship_marker


def runtime_capture_relationship_present(
    instruction: str,
    steps: Sequence[object] = (),
    plan_text: str = "",
) -> bool:
    """Whether text/DSL declares that a later action refers to this run's object."""

    corpus = "\n".join(
        [_compact_text(instruction), _compact_text(plan_text)]
        + [value for step in steps for value in _step_values(step)]
    )
    return bool(_DYNAMIC_REFERENCE_PATTERN.search(corpus))


def has_runtime_producer_candidate(steps: Sequence[object]) -> bool:
    """Whether the plan contains a state-changing action candidate."""

    return any(_is_explicit_mutation_step(step) for step in steps)


def _producer_index(
    steps: Sequence[object],
    before: int,
    *,
    allow_success_without_input: bool = False,
    allow_candidate_without_signal: bool = False,
) -> int | None:
    candidates: list[int] = []
    for index, step in enumerate(steps[:before]):
        if isinstance(step, CaptureOrderNumber):
            continue
        if _is_explicit_mutation_step(step):
            candidates.append(index)
    if not candidates:
        return None

    # Prefer a mutation-like action which is followed by a result assertion;
    # this is structural evidence and does not depend on the button's label.
    for index in reversed(candidates):
        if _has_success_assertion_after(steps, index, before):
            if allow_success_without_input or _has_input_or_selection_before(steps, index):
                return index
    # A Planner can provide a semantic mutation action without a separate
    # success assertion.  Keep that explicit signal usable.
    for index in reversed(candidates):
        if _has_input_or_selection_before(steps, index):
            return index
    if allow_candidate_without_signal:
        return candidates[-1]
    return None


def _consumer_index(steps: Sequence[object], *, after: int = -1) -> int | None:
    for index, step in enumerate(steps):
        if index <= after:
            continue
        if _step_has_context_consumer(step):
            return index
        if isinstance(step, ClickTableRowAction):
            return index
    return None


def _is_fixed_row_match(row_match: object) -> bool:
    """Return whether a row matcher names an existing literal row.

    Position/serial targets are always fixed.  For column matchers, only
    stable identifier columns (序号/编号/id/...) are treated as fixed here;
    ordinary business columns can still be normalized when a preceding
    current-run mutation is structurally proven.
    """

    if row_match is None:
        return False
    match_type = _compact_text(getattr(row_match, "type", "")).casefold()
    if match_type == "position":
        return True
    if match_type in {"column-value", "business-key"}:
        column = _compact_text(getattr(row_match, "column", ""))
        value = _compact_text(getattr(row_match, "value", ""))
        value_source = _compact_text(getattr(row_match, "value_source", "")).casefold()
        evidence_ref = _compact_text(getattr(row_match, "evidence_ref", ""))
        # Numeric values in identifier columns are the common fixed-index /
        # fixed-sequence contract (for example 序号=7).  A non-numeric value
        # such as an observed object name remains eligible for normalization
        # when a preceding mutation is otherwise proven. A value carrying a
        # complete Planner-observed provenance is explicitly an existing-row
        # contract regardless of its field name and must never be rebound to a
        # current-run producer.
        return bool(
            value
            and not _compact_text(getattr(row_match, "value_from_context", ""))
            and (
                (value_source == "planner-observed" and evidence_ref)
                or (
                    _ORDER_COLUMN_PATTERN.search(column)
                    and (
                        bool(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value))
                        or column in {"序号", "序列", "serial", "position"}
                    )
                )
            )
        )
    if match_type == "multi-column":
        conditions = list(getattr(row_match, "conditions", []) or [])
        if not conditions:
            return False
        # A multi-column match is one row identity contract. A stable literal
        # identifier plus literal corroborating columns (name/status/phone/...)
        # proves an existing row; requiring every corroborating column to look
        # like an identifier misclassifies common read-only view/edit cases as
        # create -> consume flows. Context-bound conditions remain dynamic.
        all_literal = all(
            _compact_text(getattr(condition, "value", ""))
            and not _compact_text(getattr(condition, "value_from_context", ""))
            for condition in conditions
        )
        return bool(all_literal and any(_is_fixed_row_match(condition) for condition in conditions))
    return False


def _is_fixed_row_consumer(step: object) -> bool:
    if not isinstance(step, ClickTableRowAction) or _step_has_context_consumer(step):
        return False
    if step.row is not None or _compact_text(step.serial):
        return True
    return _is_fixed_row_match(step.row_match)


def _has_only_fixed_row_consumers(steps: Sequence[object]) -> bool:
    consumers = [step for step in steps if isinstance(step, ClickTableRowAction)]
    return bool(consumers) and all(_is_fixed_row_consumer(step) for step in consumers)


def _capture_insert_index(steps: Sequence[object]) -> int | None:
    consumer_index = _consumer_index(steps)
    if consumer_index is None:
        return None
    producer_index = _producer_index(
        steps,
        consumer_index,
        allow_success_without_input=True,
        allow_candidate_without_signal=True,
    )
    if producer_index is None:
        return None
    return producer_index + 1


def runtime_capture_producer_index(plan: ActionPlan) -> int | None:
    """Return the state-producing step immediately before a capture contract."""

    capture_index = next(
        (index for index, step in enumerate(plan.steps) if isinstance(step, CaptureOrderNumber)),
        None,
    )
    if capture_index is None:
        return None
    return _producer_index(
        plan.steps,
        capture_index,
        allow_success_without_input=True,
        allow_candidate_without_signal=True,
    )


def _business_key_column(step: ClickTableRowAction) -> str:
    row_match = step.row_match
    column = _compact_text(getattr(row_match, "column", "")) if row_match is not None else ""
    if column and _ORDER_COLUMN_PATTERN.search(column):
        return column
    return "订单号"


def _is_explicit_mutation_step(step: object) -> bool:
    """Return whether a DSL step explicitly describes a state mutation.

    Planner-provided semantic fields take precedence.  The structural
    fallback deliberately looks at the action kind and nearby result/data
    steps, not at a hard-coded button/menu label.
    """

    if isinstance(step, ClickTableRowAction):
        semantic = _compact_text(step.action_semantic)
        return bool(semantic and _MUTATION_SEMANTIC_PATTERN.search(semantic))
    if isinstance(step, (ClickMenuItem, ClickText)):
        values = " ".join(_step_values(step))
        # Menu/text actions are also used for ordinary navigation.  Only an
        # explicit mutation/completion vocabulary can make them producer
        # candidates; a portal or page label must never create a run context.
        return bool(_CLICK_ACTION_MUTATION_SEMANTIC_PATTERN.search(values))
    return False


def _has_success_assertion_after(steps: Sequence[object], index: int, before: int) -> bool:
    for step in steps[index + 1 : before]:
        if isinstance(step, (ExpectAnyTextVisible, ExpectTextVisible)):
            return True
        if isinstance(step, ClickTableRowAction):
            return False
    return False


def _has_input_or_selection_before(steps: Sequence[object], index: int) -> bool:
    for step in steps[:index]:
        if isinstance(step, (SelectOption, FillField, FillRichText, AddTodo)):
            return True
        if isinstance(step, SearchAndSelect) and step.value.strip():
            # Search-and-select is also a valid business input.  The
            # relationship marker and downstream row consumer still gate the
            # fallback, so route-only searches are not rewritten by themselves.
            return True
    return False


def _convert_dynamic_row_consumer(step: ClickTableRowAction) -> ClickTableRowAction:
    if _step_has_context_consumer(step) or _is_fixed_row_consumer(step):
        return step
    return step.model_copy(
        update={
            "row_match": BusinessKeyRowMatch(
                type="business-key",
                column=_business_key_column(step),
                operator="equals",
                valueFromContext=RUNTIME_CAPTURE_CONTEXT_KEY,
            ),
            "row": None,
            "serial": None,
            "row_text": None,
            "row_text_from_context": None,
            "postcondition_from_context": list(
                dict.fromkeys([*step.postcondition_from_context, RUNTIME_CAPTURE_CONTEXT_KEY])
            ),
        }
    )


def ensure_runtime_capture_contract(
    instruction: str,
    plan_text: str,
    plan: ActionPlan,
) -> tuple[ActionPlan, bool]:
    """Insert a runtime-verified producer and bind later row consumers.

    The inserted metadata is a strategy contract, not a business value.  The
    browser helper replaces it with actual response URL/field evidence and
    refuses to continue when the current run did not produce one.
    """

    steps = list(plan.steps)
    if not requires_runtime_capture(instruction, steps, plan_text):
        return plan, False
    if any(isinstance(step, CaptureOrderNumber) for step in steps):
        return plan, False

    insert_index = _capture_insert_index(steps)
    if insert_index is None:
        return plan, False

    normalized_steps: list[object] = []
    capture = CaptureOrderNumber(
        action="capture_order_number",
        label="订单号",
        contextKey=RUNTIME_CAPTURE_CONTEXT_KEY,
        sourceType=RUNTIME_CAPTURE_SOURCE_TYPE,
        sourceRef=RUNTIME_CAPTURE_SOURCE_REF,
        evidenceRef=RUNTIME_CAPTURE_EVIDENCE_REF,
    )
    for index, step in enumerate(steps):
        if index == insert_index:
            normalized_steps.append(capture)
        if index >= insert_index and isinstance(step, ClickTableRowAction):
            step = _convert_dynamic_row_consumer(step)
        normalized_steps.append(step)

    notes = list(plan.notes)
    notes.append(
        "Contract normalizer inserted a current-run runtime capture producer and bound later business-row actions to its verified context."
    )
    return ActionPlan(steps=normalized_steps, notes=notes), True
