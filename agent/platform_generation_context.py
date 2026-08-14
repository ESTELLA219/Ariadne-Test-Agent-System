"""Rendering and executable preparation for MCP graph generation context.

The platform pins exact direct-parent versions for one generation request. A
platform Playwright version is usually a self-contained bundle, so most of its
source is shared helper implementation rather than case-specific behavior.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Iterable

from .action_schema import parse_action_plan_json
from .platform_source import PLATFORM_CASE_BODY_START_MARKER, PLATFORM_SOURCE_MARKER
from .service_schemas import PlatformDirectParentCaseVersion, PlatformGenerationContext


MAX_PARENT_CASE_BODY_CHARACTERS = 16_000

_ROUTE_HELPER_NAMES = {
    "loginWithFields",
    "clickMenuItem",
    "expandSidebarGroup",
    "clickSidebarItem",
    "clickTextAndMaybeSwitchPage",
    "searchByLabel",
    "searchAndSelectResult",
    "selectOptionByLabel",
    "expectPageOrPanelContains",
    "expectPageOrPanelNotContains",
    "toHaveURL",
}
_BUSINESS_BARRIER_HELPERS = {
    "clickTableRowAction",
    "clickPaginationPage",
    "captureOrderNumber",
    "fillRichTextEditor",
    "addTodo",
    "completeTodo",
    "closeModal",
    "returnFromDetail",
    "takeEvidenceScreenshot",
}
_CALL_PATTERN = re.compile(
    r"\b("
    + "|".join(sorted(_ROUTE_HELPER_NAMES | _BUSINESS_BARRIER_HELPERS, key=len, reverse=True))
    + r")\s*\("
)


@dataclass(frozen=True)
class PlatformPrerequisiteBundle:
    """A request-local prerequisite package derived from pinned parent versions."""

    prepared_context: str = ""
    setup_action_dsl: str = ""
    parent_version_ids: tuple[str, ...] = ()
    setup_parent_version_id: str = ""
    setup_step_count: int = 0
    extraction_note: str = ""


def _case_body(source: str) -> str:
    source = str(source or "")
    if PLATFORM_CASE_BODY_START_MARKER in source:
        return source.split(PLATFORM_CASE_BODY_START_MARKER, 1)[1].strip()
    test_starts = list(re.finditer(r"\btest\s*\(", source))
    if test_starts:
        return source[test_starts[-1].start() :].strip()
    return source.strip()


def compact_parent_case_source(source: str) -> tuple[str, bool]:
    """Return the case-specific source excerpt and whether it was compacted."""

    body = _case_body(source)
    if len(body) <= MAX_PARENT_CASE_BODY_CHARACTERS:
        return body, body != str(source or "").strip()
    head_size = MAX_PARENT_CASE_BODY_CHARACTERS * 3 // 4
    tail_size = MAX_PARENT_CASE_BODY_CHARACTERS - head_size
    omitted = max(0, len(body) - head_size - tail_size)
    excerpt = (
        body[:head_size].rstrip()
        + f"\n\n// [parent case body compacted: {omitted} characters omitted]\n\n"
        + body[-tail_size:].lstrip()
    )
    return excerpt, True


def _balanced_content(text: str, open_index: int, opener: str, closer: str) -> tuple[str, int] | None:
    depth = 0
    quote = ""
    escaped = False
    for index in range(open_index, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in {'"', "'", "`"}:
            quote = char
            continue
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index], index + 1
    return None


def _split_top_level(text: str, delimiter: str = ",") -> list[str]:
    parts: list[str] = []
    start = 0
    stack: list[str] = []
    quote = ""
    escaped = False
    pairs = {"(": ")", "[": "]", "{": "}"}
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in {'"', "'", "`"}:
            quote = char
            continue
        if char in pairs:
            stack.append(pairs[char])
            continue
        if stack and char == stack[-1]:
            stack.pop()
            continue
        if char == delimiter and not stack:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def _ts_string(value: str) -> str | None:
    candidate = value.strip()
    if len(candidate) < 2 or candidate[0] not in {'"', "'", "`"} or candidate[-1] != candidate[0]:
        return None
    if candidate[0] == "`" and "${" in candidate:
        return None
    if candidate[0] == '"':
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, str) else None
    inner = candidate[1:-1]
    return (
        inner.replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
        .replace("\\\\", "\\")
    )


def _ts_strings(value: str) -> list[str]:
    candidate = value.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        return [item for part in _split_top_level(candidate[1:-1]) if (item := _ts_string(part)) is not None]
    literal = _ts_string(candidate)
    return [literal] if literal is not None else []


def _regex_literal_alternatives(value: str) -> list[str]:
    candidate = value.strip()
    match = re.fullmatch(r"new\s+RegExp\s*\(([\s\S]*)\)", candidate)
    if not match:
        return []
    arguments = _split_top_level(match.group(1))
    pattern = _ts_string(arguments[0]) if arguments else None
    if not pattern:
        return []
    parts = re.split(r"(?<!\\)\|", pattern)
    values = [re.sub(r"\\(.)", r"\1", part).strip("^$ ") for part in parts]
    return [item for item in values if item]


def _object_values(value: str) -> dict[str, str]:
    candidate = value.strip()
    if not (candidate.startswith("{") and candidate.endswith("}")):
        return {}
    values: dict[str, str] = {}
    for field in _split_top_level(candidate[1:-1]):
        name, separator, raw_value = field.partition(":")
        if not separator:
            continue
        key = name.strip().strip("\"'`")
        if re.fullmatch(r"[A-Za-z_$][\w$]*", key):
            values[key] = raw_value.strip()
    return values


def _literal_option(options: dict[str, str], key: str) -> str | None:
    return _ts_string(options.get(key, ""))


def _bool_option(options: dict[str, str], key: str, default: bool) -> bool:
    value = options.get(key, "").strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    return default


def _credential_option(expression: str, *, default_env: str) -> tuple[str, str] | None:
    lower = expression.lower()
    env_match = re.search(r"process\.env\.([A-Z][A-Z0-9_]*)", expression)
    if env_match:
        return "env", env_match.group(1)
    platform_placeholders = {
        "{{username}}": "TEST_USERNAME",
        "{{password}}": "TEST_PASSWORD",
        "{{captcha}}": "TEST_CAPTCHA",
        "{{captchacode}}": "TEST_CAPTCHA",
        "{{imagecode}}": "TEST_CAPTCHA",
        "{{smscode}}": "TEST_SMS_CODE",
        "{{otp}}": "TEST_OTP",
        "{{mfacode}}": "TEST_MFA_CODE",
    }
    for placeholder, env_name in platform_placeholders.items():
        if placeholder in lower:
            return "env", env_name
    literal_candidates = re.findall(
        r"(?:^|\|\|)\s*([\"'`][\s\S]*?[\"'`])\s*(?:$|\|\|)",
        expression,
    )
    for candidate in literal_candidates or [expression]:
        literal = _ts_string(candidate.strip())
        if literal:
            return "literal", literal
    if default_env and expression.strip():
        return "env", default_env
    return None


def _login_step(arguments: list[str]) -> dict[str, Any] | None:
    if len(arguments) < 2:
        return None
    options = _object_values(arguments[1])
    if not options:
        return None
    step: dict[str, Any] = {"action": "login_with_fields"}
    fields = (
        ("username", "username", "usernameEnv", "TEST_USERNAME"),
        ("password", "password", "passwordEnv", "TEST_PASSWORD"),
        ("captcha", "captcha", "captchaEnv", "TEST_CAPTCHA"),
        ("smsCode", "smsCode", "smsCodeEnv", "TEST_SMS_CODE"),
        ("otp", "otp", "otpEnv", "TEST_OTP"),
        ("mfaCode", "mfaCode", "mfaCodeEnv", "TEST_MFA_CODE"),
    )
    for source_key, literal_key, env_key, default_env in fields:
        expression = options.get(source_key)
        if expression is None:
            continue
        resolved = _credential_option(expression, default_env=default_env)
        if resolved is None:
            continue
        kind, value = resolved
        step[env_key if kind == "env" else literal_key] = value
    # A password-login parent is a route asset, not a credential asset. Saved
    # platform versions can contain a fixed captcha or historical credential
    # literal after runtime hydration. Always bind that route to the current
    # platform runtime instead of replaying stale secrets in a later child job.
    uses_security_code_login = any(
        key in options for key in ("smsCode", "otp", "mfaCode")
    )
    if "password" in options and not uses_security_code_login:
        for literal_key, env_key, env_name in (
            ("username", "usernameEnv", "TEST_USERNAME"),
            ("password", "passwordEnv", "TEST_PASSWORD"),
            ("captcha", "captchaEnv", "TEST_CAPTCHA"),
        ):
            step.pop(literal_key, None)
            step[env_key] = env_name
    if not any(key in step for key in ("username", "usernameEnv")):
        step["usernameEnv"] = "TEST_USERNAME"
    return step


def _helper_step(name: str, arguments: list[str]) -> dict[str, Any] | None:
    if name == "loginWithFields":
        return _login_step(arguments)
    if name == "toHaveURL":
        texts = _ts_strings(arguments[0]) or _regex_literal_alternatives(arguments[0]) if arguments else []
        return {"action": "expect_url_contains", "text": texts[0]} if len(texts) == 1 else None
    if len(arguments) < 2:
        return None
    if name == "clickMenuItem":
        text = _ts_string(arguments[1])
        return {"action": "click_menu_item", "text": text} if text else None
    if name == "clickTextAndMaybeSwitchPage":
        text = _ts_string(arguments[1])
        if not text:
            return None
        step: dict[str, Any] = {"action": "click_text", "text": text}
        options = _object_values(arguments[2]) if len(arguments) > 2 else {}
        if scope := _literal_option(options, "scopeText"):
            step["scopeText"] = scope
        if _bool_option(options, "allowAny", False):
            step["allowAny"] = True
        return step
    if name in {"expandSidebarGroup", "clickSidebarItem"}:
        options = _object_values(arguments[1])
        text = _literal_option(options, "name")
        if not text:
            return None
        step = {
            "action": "expand_sidebar_group" if name == "expandSidebarGroup" else "click_sidebar_item",
            "text": text,
            "preferredRole": _literal_option(options, "preferredRole") or "menuitem",
            "exact": _bool_option(options, "exact", True),
            "scope": _literal_option(options, "scope") or "sidebar",
        }
        for source_key, target_key in (
            ("expectedChild", "expectedChild"),
            ("parentName", "parentName"),
            ("expectedUrlContains", "expectedUrlContains"),
            ("expectedText", "expectedText"),
        ):
            if literal := _literal_option(options, source_key):
                step[target_key] = literal
        return step
    if name in {"searchByLabel", "searchAndSelectResult", "selectOptionByLabel"}:
        options = _object_values(arguments[1])
        label = _literal_option(options, "label")
        if not label:
            return None
        if name == "selectOptionByLabel":
            option = _literal_option(options, "option")
            return {"action": "select_option", "label": label, "option": option} if option else None
        value = _literal_option(options, "value")
        if not value:
            return None
        if name == "searchAndSelectResult":
            result_text = _literal_option(options, "resultText")
            return (
                {"action": "search_and_select", "label": label, "value": value, "resultText": result_text}
                if result_text
                else None
            )
        step = {"action": "search", "label": label, "value": value}
        if expected := _literal_option(options, "expectedResult"):
            step["expectedResult"] = expected
        return step
    if name == "expectPageOrPanelContains":
        texts = _ts_strings(arguments[1]) or _regex_literal_alternatives(arguments[1])
        if not texts:
            return None
        if len(texts) == 1:
            return {"action": "expect_text_visible", "text": texts[0]}
        if arguments[1].lstrip().startswith("new RegExp"):
            return {"action": "expect_any_text_visible", "texts": texts}
        return {"action": "expect_page_or_panel_contains", "texts": texts}
    if name == "expectPageOrPanelNotContains":
        texts = _ts_strings(arguments[1])
        return {"action": "expect_text_not_visible", "texts": texts} if texts else None
    return None


def _agent_generated_source(source: str) -> bool:
    return bool(
        PLATFORM_SOURCE_MARKER in source
        or PLATFORM_CASE_BODY_START_MARKER in source
        or re.search(r"from\s*['\"]\.\./helpers(?:/index)?['\"]", source)
    )


def extract_parent_setup_action_dsl(parent: PlatformDirectParentCaseVersion) -> tuple[str, str]:
    """Reverse only the route-safe prefix of an Agent-generated parent spec.

    Arbitrary platform TypeScript is never interpreted as setup. The parser is
    intentionally limited to calls emitted by ``action_codegen`` and stops at a
    business-action barrier.
    """

    source = parent.source_content
    if parent.case_type != "playwright-ui" or not _agent_generated_source(source):
        return "", "Parent source is not a recognized Agent-generated Playwright route."

    body = _case_body(source)
    steps: list[dict[str, Any]] = []
    for match in _CALL_PATTERN.finditer(body):
        name = match.group(1)
        if name in _BUSINESS_BARRIER_HELPERS:
            break
        balanced = _balanced_content(body, match.end() - 1, "(", ")")
        if balanced is None:
            continue
        step = _helper_step(name, _split_top_level(balanced[0]))
        if step is not None:
            steps.append(step)

    if not steps or not any(not str(step.get("action", "")).startswith("expect_") for step in steps):
        return "", "No deterministic route-safe Action DSL prefix was recoverable from the parent case body."

    payload = {
        "steps": steps,
        "notes": [
            "Reconstructed deterministically from the pinned direct-parent Agent Playwright case body.",
            f"Parent platform case version: {parent.platform_case_version_id}.",
        ],
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        plan = parse_action_plan_json(serialized)
    except ValueError as exc:
        return "", f"Recovered parent route failed Action DSL validation: {exc}"
    return serialized, f"Recovered {len(plan.steps)} route-safe prerequisite steps."


def _parent_context_lines(parent: PlatformDirectParentCaseVersion) -> Iterable[str]:
    yield f"- Parent case/version: {parent.case_code or parent.platform_case_id} / {parent.platform_case_version_id}"
    if parent.name:
        yield f"  Name: {parent.name}"
    if parent.description:
        yield f"  Description: {parent.description}"
    if parent.precondition:
        yield f"  Preconditions: {parent.precondition}"
    for index, step in enumerate(parent.steps, start=1):
        yield f"  Step {index}: {step.action}"
        if step.expected_result:
            yield f"    Expected checkpoint: {step.expected_result}"
    if parent.source_content_sha256:
        yield f"  Source SHA-256: {parent.source_content_sha256}"


def build_platform_prerequisite_bundle(context: PlatformGenerationContext) -> PlatformPrerequisiteBundle:
    """Build compact route context plus executable setup for one direct parent."""

    if not context.target_case_in_graph or not context.direct_parent_case_versions:
        return PlatformPrerequisiteBundle()

    parents = context.direct_parent_case_versions
    parent_ids = tuple(parent.platform_case_version_id for parent in parents)
    context_lines = [
        "# Platform direct-parent prerequisite context",
        "The platform pinned these exact direct-parent versions for this target case.",
        "Use their completed route/checkpoint as the starting point and explore only the unresolved target-specific tail.",
    ]
    for parent in parents:
        context_lines.extend(_parent_context_lines(parent))

    if len(parents) != 1:
        note = (
            "Multiple direct parents are peer prerequisites; no execution order was supplied, so the Agent did not "
            "concatenate them into setup Action DSL. Planner must use all non-conflicting route evidence."
        )
        context_lines.append(note)
        return PlatformPrerequisiteBundle(
            prepared_context="\n".join(context_lines),
            parent_version_ids=parent_ids,
            extraction_note=note,
        )

    setup_action_dsl, note = extract_parent_setup_action_dsl(parents[0])
    context_lines.append(note)
    if setup_action_dsl:
        context_lines.append(
            "The Agent reconstructed and will replay the deterministic parent route prefix in the current Planner browser; "
            "Generator will prepend the same prefix so the final Playwright test remains self-contained from the initial URL."
        )
        step_count = len(parse_action_plan_json(setup_action_dsl).steps)
    else:
        context_lines.append(
            "No executable prefix was proven. Treat the parent steps as a route blueprint and reproduce that known route "
            "before exploring the target tail; do not invent a different portal or restart unrelated exploration."
        )
        step_count = 0
    return PlatformPrerequisiteBundle(
        prepared_context="\n".join(context_lines),
        setup_action_dsl=setup_action_dsl,
        parent_version_ids=parent_ids,
        setup_parent_version_id=parents[0].platform_case_version_id if setup_action_dsl else "",
        setup_step_count=step_count,
        extraction_note=note,
    )


def render_platform_generation_context(
    context: PlatformGenerationContext,
    *,
    include_source: bool,
) -> str:
    """Render graph evidence without sending bundled helper implementations."""

    if not context.target_case_in_graph:
        return ""
    payload = context.model_dump(mode="json")
    for parent in payload["direct_parent_case_versions"]:
        source = str(parent.pop("source_content", "") or "")
        parent["source_content_available"] = bool(source.strip())
        parent["source_content_characters"] = len(source)
        if include_source and source.strip():
            excerpt, compacted = compact_parent_case_source(source)
            parent["case_body_source_excerpt"] = excerpt
            parent["source_helper_bundle_omitted"] = compacted
            parent["case_body_source_characters"] = len(excerpt)
    policy = [
        "This JSON was pinned by the user-side test platform before the MCP request was sent.",
        "It is the only graph/history source available to this Agent and remains read-only request evidence.",
        (
            "Only the case-specific Playwright body excerpt is included; the shared self-contained helper bundle is omitted."
            if include_source
            else "Parent source is withheld from this stage; use immutable definitions, steps, and checkpoints."
        ),
        (
            "A deterministic parent route may be replayed only when the Agent reconstructs schema-valid setup Action DSL "
            "from a recognized Agent-generated source body. Otherwise this context is a route blueprint, not proof that a parent ran."
        ),
        (
            "Only direct parents are present. Multiple parents are peer prerequisite evidence: use all "
            "non-conflicting information that is relevant to the target, but never invent an execution "
            "order between the parents."
        ),
        "Keep the target instruction authoritative. Never substitute another portal, tenant, module, or business endpoint from a conflicting parent.",
        "The generated test must remain self-contained from the initial URL. Reuse the parent route and focus new exploration on the unresolved target-specific tail.",
    ]
    return "\n".join(
        [
            *policy,
            "",
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        ]
    )
