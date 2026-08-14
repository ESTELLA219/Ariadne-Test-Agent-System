"""Shape-agnostic detail-view contracts shared by Generator and Healer."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .action_models import (
    ActionPlan,
    ClickTableRowAction,
    ClickText,
    CloseModal,
    ExpectModalClosed,
    ExpectModalOpen,
    ExpectPageOrPanelContains,
    ExpectUrlContains,
    ReturnFromDetail,
)


DETAIL_TRIGGER_MARKERS = (
    "detail",
    "details",
    "view detail",
    "view details",
    "\u67e5\u770b",
    "\u67e5\u770b\u8be6\u60c5",
    "\u8be6\u60c5",
)

DETAIL_PAGE_EVIDENCE_MARKERS = (
    'navigation "breadcrumb"',
    "[selected]",
    "tabpanel",
    "role=tabpanel",
    "application content",
    "\u7533\u8bf7\u5185\u5bb9",
    "\u8be6\u60c5\u9875",
    "\u8be6\u60c5\u9875\u9762",
)

MODAL_ONLY_CODE_MARKERS = (
    "detailSurfaceLocator",
    "expectDetailsWindowOpen",
    "expectModalOpen",
    ".ant-modal",
    ".ant-drawer",
    ".el-dialog",
    ".el-drawer",
    '[role="dialog"]',
    "[aria-modal=",
)

# These are action/control labels, not evidence that the detail surface was
# opened.  Keep this list deliberately exact: a business title such as
# ``订单详情`` or ``查看详情记录`` is still a valid observed detail marker.
DETAIL_CONTROL_ASSERTION_TEXTS = (
    "查看",
    "查看详情",
    "详细",
    "详细信息",
    "详情",
    "view",
    "view detail",
    "view details",
    "detail",
    "details",
    "open detail",
    "open details",
)

DETAIL_ROUTE_MARKERS = (
    "/detail",
    "/details",
    "#detail",
    "#details",
    "detail=",
    "details=",
    "\u8be6\u60c5",
    "\u67e5\u770b\u8be6\u60c5",
)

DETAIL_SNAPSHOT_TEXT_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:text|heading|paragraph|static\s+text|cell)\s*[:\uff1a]\s*(?P<value>.+?)\s*$"
)
DETAIL_ARIA_TITLE_PATTERN = re.compile(
    r"(?im)^\s*[-*]\s*(?:dialog|heading)\s+\"(?P<value>[^\"\r\n]+)\""
)


@dataclass(frozen=True)
class DetailAssertionEvidence:
    """Observed evidence that can safely become a detail postcondition."""

    title: str = ""
    body_texts: tuple[str, ...] = ()
    observed_url: str = ""

    @property
    def url_marker(self) -> str:
        return _detail_url_marker(self.observed_url)

    @property
    def content_texts(self) -> tuple[str, ...]:
        values = [self.title, *self.body_texts]
        return tuple(_dedupe_texts(value for value in values if _safe_detail_assertion_text(value)))


@dataclass(frozen=True)
class DetailPresentationEvidence:
    mismatch: bool
    has_detail_trigger: bool
    has_modal_only_oracle: bool
    has_page_or_tab_evidence: bool
    reasons: tuple[str, ...]


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _clean_observed_value(value: object) -> str:
    cleaned = str(value or "").strip()
    cleaned = cleaned.replace("\\/", "/")
    cleaned = cleaned.rstrip(",;")
    if cleaned.startswith("`") and cleaned.endswith("`"):
        cleaned = cleaned[1:-1].strip()
    elif len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        cleaned = cleaned[1:-1].strip()
    elif len(cleaned) >= 2 and cleaned[0] in {"\u201c", "\u2018"} and cleaned[-1] in {"\u201d", "\u2019"}:
        cleaned = cleaned[1:-1].strip()
    return re.sub(r"\s+", " ", cleaned).strip()


def _dedupe_texts(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_value in values:
        value = _clean_observed_value(raw_value)
        compact = _compact(value)
        if not value or compact in seen:
            continue
        seen.add(compact)
        result.append(value)
    return result


def is_detail_control_assertion_text(value: str) -> bool:
    """Return True for a click/control label that must not be detail content."""

    compact = _compact(value)
    if not compact:
        return False
    if compact in {_compact(marker) for marker in DETAIL_CONTROL_ASSERTION_TEXTS}:
        return True
    return bool(
        re.fullmatch(
            r"(?:\u67e5\u770b|\u6253\u5f00)(?:\u8be6\u60c5|\u8be6\u7ec6\u4fe1\u606f)(?:\u9875|\u9875\u9762)?",
            compact,
            flags=re.I,
        )
    )


def _safe_detail_assertion_text(value: str) -> bool:
    cleaned = _clean_observed_value(value)
    if not cleaned or is_detail_control_assertion_text(cleaned):
        return False
    if len(_compact(cleaned)) < 2:
        return False
    return True


def _extract_labeled_values(text: str, labels: Iterable[str]) -> list[str]:
    if not text:
        return []
    names = "|".join(re.escape(str(label)) for label in labels if str(label))
    if not names:
        return []
    line_pattern = re.compile(
        rf"(?im)^\s*(?:[-*]\s*)?(?:\"?(?:{names})\"?)\s*[:=\uff1a]\s*(?P<value>.+?)\s*$"
    )
    values = [
        value
        for match in line_pattern.finditer(text)
        if (value := _clean_observed_value(match.group("value")))
    ]
    # Runner often embeds AGENT_ACTIVE_PAGE_CONTEXT as one JSON object on a
    # single stderr line, so the field is not at the beginning of a line.
    inline_pattern = re.compile(
        rf"(?i)(?<![A-Za-z0-9_])(?:\"?(?:{names})\"?)\s*[:=\uff1a]\s*"
        r"(?P<value>\"(?:\\.|[^\"\\])*\"|`[^`\r\n]*`|[^,\r\n}}]+)"
    )
    values.extend(
        value
        for match in inline_pattern.finditer(text)
        if (value := _clean_observed_value(match.group("value")))
    )
    return _dedupe_texts(values)


def _active_page_chunks(text: str) -> list[str]:
    chunks: list[str] = []
    for match in re.finditer(r"(?i)\"?(?:activePage|active_page)\"?\s*:", text or ""):
        chunks.append(text[match.start() : match.start() + 8000])
    return chunks


def _extract_snapshot_body_texts(text: str) -> list[str]:
    lower = (text or "").casefold()
    if not any(
        marker in lower
        for marker in (
            "tabpanel",
            "dialog",
            "drawer",
            "role=tabpanel",
            "activepage snapshot",
            "accessibility snapshot",
            "page snapshot",
            "playwright snapshot",
        )
    ):
        return []
    # Prefer the last visible detail boundary so global navigation and sidebar
    # labels cannot masquerade as detail正文 when a dialog is open over a list.
    boundaries = list(re.finditer(r"(?im)^\s*[-*]\s*(?:tabpanel|dialog|drawer)\b", text))
    panel_start = boundaries[-1].start() if boundaries else lower.find("tabpanel")
    snapshot_text = text[panel_start:] if panel_start >= 0 else text
    values: list[str] = []
    values.extend(
        _clean_observed_value(match.group("value"))
        for match in DETAIL_ARIA_TITLE_PATTERN.finditer(snapshot_text)
        if _safe_detail_assertion_text(match.group("value"))
    )
    for match in DETAIL_SNAPSHOT_TEXT_PATTERN.finditer(snapshot_text):
        value = _clean_observed_value(match.group("value"))
        if not _safe_detail_assertion_text(value):
            continue
        if value.endswith((":", "\uff1a")):
            continue
        if any(
            marker in _compact(value)
            for marker in (
                "navigation",
                "breadcrumb",
                "tabpanel",
                "application content",
                "\u5e94\u7528\u5185\u5bb9",
            )
        ):
            continue
        values.append(value)
    return _dedupe_texts(values)


def _detail_url_marker(url: str) -> str:
    cleaned = _clean_observed_value(url)
    if not cleaned:
        return ""
    hash_route = re.search(r"#(?P<route>/[^?#\s]*)", cleaned)
    candidate = f"#{hash_route.group('route')}" if hash_route else ""
    if not candidate:
        path = re.match(r"^[a-z][a-z0-9+.-]*://[^/]+(?P<path>/[^?#\s]*)", cleaned, re.I)
        if path and path.group("path") not in {"", "/"}:
            candidate = path.group("path")
        elif cleaned.startswith(("/", "#")):
            candidate = cleaned.split("?", 1)[0]
    if not candidate:
        return ""
    lower = candidate.casefold()
    return candidate if any(marker.casefold() in lower for marker in DETAIL_ROUTE_MARKERS) else ""


def _looks_like_detail_title(value: str) -> bool:
    compact = _compact(value)
    return bool(compact) and any(
        marker in compact
        for marker in ("detail", "details", "\u8be6\u60c5", "\u67e5\u770b\u8be6\u60c5")
    )


def extract_detail_assertion_evidence(
    context: str = "",
    *,
    observed_url: str = "",
    observed_title: str = "",
    observed_snapshot: str = "",
) -> DetailAssertionEvidence:
    """Extract only explicit active/detail observations from plan or Runner text.

    URL extraction is intentionally route-based and requires a detail marker;
    this prevents the initial login/workbench URL from becoming a guessed
    postcondition.  Direct ``observed_*`` values are used only by callers that
    already received them from an active page context.
    """

    sources = [str(context or ""), str(observed_snapshot or "")]
    url_values: list[str] = []
    title_values: list[str] = []
    body_values: list[str] = []
    for source in sources:
        url_values.extend(
            _extract_labeled_values(
                source,
                (
                    "active_page_url",
                    "activePageUrl",
                    "current_url",
                    "currentUrl",
                    "page_url",
                    "pageUrl",
                    "detail_url",
                    "detailUrl",
                    "\u8be6\u60c5URL",
                    "URL",
                ),
            )
        )
        title_values.extend(
            _extract_labeled_values(
                source,
                (
                    "active_page_title",
                    "activePageTitle",
                    "page_title",
                    "pageTitle",
                    "detail_title",
                    "detailTitle",
                    "\u8be6\u60c5\u9875\u6807\u9898",
                    "\u9875\u9762\u6807\u9898",
                ),
            )
        )
        body_values.extend(_extract_snapshot_body_texts(source))
        for chunk in _active_page_chunks(source):
            url_values.extend(_extract_labeled_values(chunk, ("url",)))
            title_values.extend(_extract_labeled_values(chunk, ("title",)))

    direct_url = _clean_observed_value(observed_url)
    direct_title = _clean_observed_value(observed_title)
    detail_urls = [value for value in url_values if _detail_url_marker(value)]
    detail_url = detail_urls[-1] if detail_urls else ""
    if direct_url and (
        _detail_url_marker(direct_url)
        or _looks_like_detail_title(direct_title)
        or any(_looks_like_detail_title(value) for value in title_values)
    ):
        detail_url = direct_url

    detail_url_marker = _detail_url_marker(detail_url)
    candidate_titles = [value for value in title_values if _safe_detail_assertion_text(value)]
    if direct_title and _safe_detail_assertion_text(direct_title):
        candidate_titles.append(direct_title)
    detail_titles = [value for value in candidate_titles if _looks_like_detail_title(value)]
    if detail_titles:
        title = detail_titles[-1]
    elif detail_url_marker and candidate_titles:
        title = candidate_titles[-1]
    else:
        title = ""

    if observed_snapshot:
        body_values.extend(_extract_snapshot_body_texts(observed_snapshot))
    body_texts = tuple(
        value
        for value in _dedupe_texts(body_values)
        if _safe_detail_assertion_text(value)
        and _compact(value) != _compact(title)
    )
    return DetailAssertionEvidence(
        title=title,
        body_texts=body_texts,
        observed_url=detail_url,
    )


def is_detail_trigger_text(value: str) -> bool:
    compact = _compact(value)
    return any(_compact(marker) in compact for marker in DETAIL_TRIGGER_MARKERS)


def is_detail_trigger_step(step: object) -> bool:
    if isinstance(step, ClickTableRowAction):
        return any(
            is_detail_trigger_text(value)
            for value in (
                step.action_text,
                step.action_semantic,
                *step.accepted_action_names,
            )
            if value
        )
    if isinstance(step, ClickText):
        return is_detail_trigger_text(step.text)
    return False


def plan_requires_modal_shape(plan_text: str) -> bool:
    """Return True only when presentation shape itself is an explicit requirement."""

    text = re.sub(r"```.*?```", " ", plan_text or "", flags=re.S).lower()
    patterns = (
        r"must\s+(?:open|appear|render)\s+(?:in|as)\s+(?:a\s+)?(?:modal|dialog|drawer)",
        r"verify\s+(?:the\s+)?(?:modal|dialog|drawer)\s+(?:itself|container|presentation)",
        r"(?:\u5fc5\u987b|\u5e94\u5f53|\u9700\u8981).{0,10}(?:\u4ee5|\u4f5c\u4e3a).{0,6}(?:\u5f39\u7a97|\u5bf9\u8bdd\u6846|\u62bd\u5c49).{0,8}(?:\u6253\u5f00|\u5c55\u793a|\u5448\u73b0)",
        r"\u9a8c\u8bc1.{0,8}(?:\u5f39\u7a97|\u5bf9\u8bdd\u6846|\u62bd\u5c49).{0,8}(?:\u5f62\u6001|\u6837\u5f0f|\u5bb9\u5668\u672c\u8eab)",
    )
    return any(re.search(pattern, text, flags=re.I) for pattern in patterns)


def detail_presentation_evidence(failure_context: str) -> DetailPresentationEvidence:
    lower = (failure_context or "").casefold()
    has_detail_trigger = any(
        marker in lower
        for marker in (
            "detail",
            "detailswindow",
            "detailsurfacelocator",
            "\u67e5\u770b\u8be6\u60c5",
            "\u8be6\u60c5",
        )
    )
    has_modal_only_oracle = any(marker.lower() in lower for marker in MODAL_ONLY_CODE_MARKERS) or any(
        marker in lower
        for marker in (
            "modal or drawer",
            "\u5f39\u7a97\u6216\u62bd\u5c49",
        )
    )

    structural_markers = sum(marker in lower for marker in DETAIL_PAGE_EVIDENCE_MARKERS)
    disabled_controls = len(re.findall(r"\[(?:disabled|readonly)\]", lower))
    observed_detail = extract_detail_assertion_evidence(failure_context)
    has_observed_detail_route = bool(observed_detail.url_marker)
    has_observed_detail_title = bool(observed_detail.title)
    has_observed_detail_body = bool(observed_detail.body_texts)
    has_shape_agnostic_oracle = any(
        marker in lower
        for marker in (
            "expectpageorpanelcontains",
            "expected page, dialog, drawer, or content panel to contain",
        )
    )
    assertion_lines = "\n".join(
        line
        for line in lower.splitlines()
        if "expectpageorpanelcontains" in line
        or "expected page, dialog, drawer, or content panel to contain" in line
    )
    has_control_text_oracle = any(
        _compact(marker) in _compact(assertion_lines)
        for marker in DETAIL_CONTROL_ASSERTION_TEXTS
    )
    has_page_or_tab_evidence = (
        structural_markers >= 2
        or ("tabpanel" in lower and disabled_controls >= 2)
        or ('navigation "breadcrumb"' in lower and disabled_controls >= 3)
        or has_observed_detail_route
        or has_observed_detail_title
        or has_observed_detail_body
    )

    reasons: list[str] = []
    if has_modal_only_oracle:
        reasons.append("failing code only accepts modal/drawer containers")
    if has_page_or_tab_evidence:
        reasons.append("Playwright snapshot shows breadcrumb/tab/readonly detail content on the current page")
    if has_observed_detail_route:
        reasons.append("Runner observed a detail URL on the active page")
    if has_observed_detail_title:
        reasons.append("Runner observed a detail page title")
    if has_observed_detail_body:
        reasons.append("Runner observed detail body text")
    if has_control_text_oracle:
        reasons.append("the detail assertion includes the view control label instead of detail evidence")
    if has_detail_trigger:
        reasons.append("the failed flow is a detail/view action")

    mismatch = has_detail_trigger and has_page_or_tab_evidence and (
        (has_modal_only_oracle and not has_shape_agnostic_oracle)
        or (has_shape_agnostic_oracle and has_control_text_oracle)
    )

    return DetailPresentationEvidence(
        mismatch=mismatch,
        has_detail_trigger=has_detail_trigger,
        has_modal_only_oracle=has_modal_only_oracle,
        has_page_or_tab_evidence=has_page_or_tab_evidence,
        reasons=tuple(reasons),
    )


def code_uses_shape_agnostic_detail_oracle(code: str) -> bool:
    lower = (code or "").lower()
    return (
        "expectpageorpanelcontains" in lower
        or "expectdetailview" in lower
        or "[role=\"tabpanel\"]" in lower
        or "[role='tabpanel']" in lower
        or "navigation \"breadcrumb\"" in lower
    )


def code_uses_modal_only_detail_oracle(code: str) -> bool:
    lower = (code or "").lower()
    has_detail_code = any(marker.lower() in lower for marker in MODAL_ONLY_CODE_MARKERS)
    return has_detail_code and not code_uses_shape_agnostic_detail_oracle(code)


def _detail_texts(title: str | None, trigger_text: str) -> list[str]:
    candidates = [str(title or "").strip(), str(trigger_text or "").strip()]
    cleaned = _dedupe_texts(value for value in candidates if _safe_detail_assertion_text(value))
    return cleaned or ["\u8be6\u60c5"]


def _text_matches_observation(value: str, observed: Iterable[str]) -> bool:
    normalized = _compact(value)
    if not normalized:
        return False
    return any(
        normalized == _compact(candidate)
        or (
            len(normalized) >= 3
            and len(_compact(candidate)) >= 3
            and (normalized in _compact(candidate) or _compact(candidate) in normalized)
        )
        for candidate in observed
    )


def _detail_assertion_texts(
    original: Iterable[str],
    evidence: DetailAssertionEvidence,
    *,
    title: str | None,
    trigger_text: str,
) -> list[str]:
    original_values = _dedupe_texts(original)
    safe_original = [value for value in original_values if _safe_detail_assertion_text(value)]
    evidence_values = list(evidence.content_texts)
    removed_control_text = len(safe_original) != len(original_values)

    if evidence_values:
        matched = [
            value
            for value in safe_original
            if _text_matches_observation(value, evidence_values)
        ]
        if matched:
            return _dedupe_texts(matched)
        # A fresh body snapshot is stronger than a guessed control label.  Do
        # not carry unrelated table/list text into the detail assertion.
        if evidence.body_texts:
            return _dedupe_texts(evidence.body_texts[:1])
        if evidence.title:
            # A directly observed detail title is a sufficient stable
            # postcondition; do not keep an unobserved all-of field list that
            # can deadlock an otherwise successful detail exploration.
            return [evidence.title]
    if not removed_control_text and safe_original:
        return safe_original
    if safe_original:
        return safe_original
    if evidence_values:
        return _dedupe_texts(evidence_values[:1])
    if evidence.url_marker:
        # The observed URL is itself the detail postcondition.  Avoid falling
        # back to the generic action label when a route assertion is available.
        return []
    return _detail_texts(title, trigger_text)


def _detail_return_title(
    requested_title: str | None,
    evidence: DetailAssertionEvidence,
) -> str | None:
    requested = _clean_observed_value(requested_title)
    if requested and not is_detail_control_assertion_text(requested):
        return requested
    return evidence.title or requested or None


def _detail_window_has_url_assertion(steps: list[object], start: int) -> bool:
    for candidate in steps[start:]:
        if isinstance(candidate, (CloseModal, ExpectModalClosed, ReturnFromDetail)):
            return False
        if isinstance(candidate, ExpectUrlContains):
            return True
    return False


def _only_detail_control_texts(values: Iterable[str]) -> bool:
    cleaned = _dedupe_texts(values)
    return bool(cleaned) and all(is_detail_control_assertion_text(value) for value in cleaned)


def normalize_detail_presentation_actions(
    plan: ActionPlan,
    *,
    plan_text: str = "",
    evidence_context: str = "",
    observed_detail_url: str = "",
    observed_detail_title: str = "",
    observed_detail_body: Iterable[str] = (),
    force_shape_agnostic: bool = False,
) -> tuple[ActionPlan, bool]:
    """Normalize detail assertions to observed title/body/URL evidence.

    A row action label such as ``查看详情`` proves how the detail surface was
    opened; it does not prove what the detail surface contains.  The same
    contract is used by the initial Generator and by Healer recovery so a
    model cannot reintroduce that label as an all-of content assertion.
    """

    if plan_requires_modal_shape(plan_text) and not force_shape_agnostic:
        return plan, False

    direct_body = tuple(str(value).strip() for value in observed_detail_body if str(value).strip())
    evidence = extract_detail_assertion_evidence(
        "\n\n".join(part for part in (plan_text, evidence_context) if part),
        observed_url=observed_detail_url,
        observed_title=observed_detail_title,
        observed_snapshot="",
    )
    if direct_body:
        evidence = DetailAssertionEvidence(
            title=evidence.title,
            body_texts=tuple(_dedupe_texts([*evidence.body_texts, *direct_body])),
            observed_url=evidence.observed_url,
        )

    normalized: list[object] = []
    detail_trigger = ""
    generalized_detail = False
    detail_content_asserted = False
    changed = False
    index = 0
    while index < len(plan.steps):
        step = plan.steps[index]
        if is_detail_trigger_step(step):
            detail_trigger = (
                step.action_text
                or step.action_semantic
                or next((name for name in step.accepted_action_names if name), "")
                if isinstance(step, ClickTableRowAction)
                else step.text
            )
            generalized_detail = False
            detail_content_asserted = False
            normalized_step = step
            if isinstance(step, ClickTableRowAction) and step.postcondition_texts:
                postcondition_texts = _detail_assertion_texts(
                    step.postcondition_texts,
                    evidence,
                    title=None,
                    trigger_text=detail_trigger,
                )
                normalized_step = step.model_copy(update={"postcondition_texts": postcondition_texts})
                changed = changed or postcondition_texts != list(step.postcondition_texts)
                detail_content_asserted = bool(postcondition_texts)
            normalized.append(normalized_step)
            index += 1
            continue

        if detail_trigger and isinstance(step, ExpectPageOrPanelContains):
            assertion_texts = (
                []
                if detail_content_asserted and _only_detail_control_texts(step.texts)
                else _detail_assertion_texts(
                    step.texts,
                    evidence,
                    title=None,
                    trigger_text=detail_trigger,
                )
            )
            if assertion_texts:
                normalized_step = step.model_copy(update={"texts": assertion_texts})
                normalized.append(normalized_step)
                detail_content_asserted = True
            changed = changed or assertion_texts != list(step.texts)
            if evidence.url_marker and not _detail_window_has_url_assertion(plan.steps, index + 1):
                normalized.append(
                    ExpectUrlContains(action="expect_url_contains", text=evidence.url_marker)
                )
                changed = True
            generalized_detail = True
            index += 1
            continue

        if detail_trigger and isinstance(step, ExpectModalOpen):
            following = plan.steps[index + 1] if index + 1 < len(plan.steps) else None
            if isinstance(following, ExpectPageOrPanelContains):
                assertion_texts = (
                    []
                    if detail_content_asserted and _only_detail_control_texts(following.texts)
                    else _detail_assertion_texts(
                        following.texts,
                        evidence,
                        title=step.title,
                        trigger_text=detail_trigger,
                    )
                )
                if assertion_texts:
                    normalized.append(following.model_copy(update={"texts": assertion_texts}))
                    detail_content_asserted = True
                changed = changed or assertion_texts != list(following.texts)
                if evidence.url_marker and not _detail_window_has_url_assertion(plan.steps, index + 2):
                    normalized.append(
                        ExpectUrlContains(action="expect_url_contains", text=evidence.url_marker)
                    )
                index += 2
            else:
                assertion_texts = (
                    []
                    if detail_content_asserted
                    else _detail_assertion_texts(
                        (),
                        evidence,
                        title=step.title,
                        trigger_text=detail_trigger,
                    )
                )
                if assertion_texts:
                    normalized.append(
                        ExpectPageOrPanelContains(
                            action="expect_page_or_panel_contains",
                            texts=assertion_texts,
                            timeout=30000,
                        )
                    )
                    detail_content_asserted = True
                if evidence.url_marker:
                    normalized.append(
                        ExpectUrlContains(action="expect_url_contains", text=evidence.url_marker)
                    )
                index += 1
            generalized_detail = True
            changed = True
            continue

        if detail_trigger and isinstance(step, ExpectUrlContains):
            normalized.append(step)
            generalized_detail = True
            index += 1
            continue

        if detail_trigger and generalized_detail and isinstance(step, CloseModal):
            normalized.append(
                ReturnFromDetail(
                    action="return_from_detail",
                    title=_detail_return_title(step.title, evidence),
                    timeout=30000,
                )
            )
            following = plan.steps[index + 1] if index + 1 < len(plan.steps) else None
            index += 2 if isinstance(following, ExpectModalClosed) else 1
            detail_trigger = ""
            generalized_detail = False
            detail_content_asserted = False
            changed = True
            continue

        if detail_trigger and generalized_detail and isinstance(step, ReturnFromDetail):
            title = _detail_return_title(step.title, evidence)
            normalized.append(step.model_copy(update={"title": title}))
            changed = changed or title != step.title
            detail_trigger = ""
            generalized_detail = False
            detail_content_asserted = False
            index += 1
            continue

        if detail_trigger and generalized_detail and isinstance(step, ExpectModalClosed):
            index += 1
            changed = True
            continue

        normalized.append(step)
        index += 1

    if not changed:
        return plan, False
    return ActionPlan(
        steps=normalized,
        notes=[
            *plan.notes,
            "Detail contract normalizer removed view-control labels from content assertions and used observed detail title/body/URL evidence with shape-aware return.",
        ],
    ), True
