"""Shared context budgeting and compaction helpers for LLM-facing Agent calls."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from .safety import redact_sensitive_text


SectionRole = Literal["must_keep", "summarized", "reference_only"]

DEFAULT_STAGE_TARGET_TOKENS = {
    "architect": 50_000,
    "planner": 80_000,
    "generator": 60_000,
    "healer": 90_000,
    "full_agent": 80_000,
}
DEFAULT_TARGET_TOKENS = 120_000
DEFAULT_HARD_TOKENS = 180_000


@dataclass(frozen=True)
class ArtifactRef:
    kind: str
    path: str = ""
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextSection:
    title: str
    content: str = ""
    role: SectionRole = "summarized"
    max_tokens: int | None = None
    refs: list[ArtifactRef] = field(default_factory=list)


@dataclass(frozen=True)
class ContextBudgetResult:
    rendered: str
    estimated_tokens: int
    target_tokens: int
    hard_tokens: int
    compressed: bool
    section_tokens: dict[str, int]
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ContextBundle:
    stage: str
    sections: list[ContextSection]
    target_tokens: int | None = None
    hard_tokens: int | None = None

    def render(self) -> ContextBudgetResult:
        return render_context_bundle(self)


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


def context_target_tokens(stage: str) -> int:
    stage_key = stage.upper().replace("-", "_")
    default = DEFAULT_STAGE_TARGET_TOKENS.get(stage, DEFAULT_TARGET_TOKENS)
    global_target = _env_int(
        "AGENT_CONTEXT_TARGET_TOKENS",
        default,
        minimum=8_000,
        maximum=DEFAULT_HARD_TOKENS,
    )
    return _env_int(
        f"{stage_key}_CONTEXT_TARGET_TOKENS",
        global_target,
        minimum=8_000,
        maximum=DEFAULT_HARD_TOKENS,
    )


def context_hard_tokens(stage: str) -> int:
    stage_key = stage.upper().replace("-", "_")
    target = context_target_tokens(stage)
    global_hard = _env_int(
        "AGENT_CONTEXT_HARD_TOKENS",
        DEFAULT_HARD_TOKENS,
        minimum=target,
        maximum=256_000,
    )
    return _env_int(
        f"{stage_key}_CONTEXT_HARD_TOKENS",
        global_hard,
        minimum=target,
        maximum=256_000,
    )


def estimate_text_tokens(text: str) -> int:
    """Approximate tokens without depending on a tokenizer package."""

    if not text:
        return 0
    cjk_chars = len(re.findall(r"[\u3400-\u9fff]", text))
    non_cjk_chars = max(0, len(text) - cjk_chars)
    return max(1, cjk_chars + (non_cjk_chars + 3) // 4)


def compact_text(text: str, max_tokens: int, *, mode: Literal["head", "tail", "middle"] = "middle") -> str:
    cleaned = redact_sensitive_text(str(text or "").strip())
    if not cleaned or estimate_text_tokens(cleaned) <= max_tokens:
        return cleaned

    max_tokens = max(32, max_tokens)
    max_chars = max(128, max_tokens * 4)
    while estimate_text_tokens(cleaned[:max_chars]) > max_tokens and max_chars > 128:
        max_chars = max(128, int(max_chars * 0.8))

    omitted_note = f"\n\n[context compacted: original approx {estimate_text_tokens(cleaned)} tokens]"
    if mode == "head":
        return cleaned[:max_chars].rstrip() + omitted_note
    if mode == "tail":
        return omitted_note + "\n\n" + cleaned[-max_chars:].lstrip()

    head_chars = max(64, max_chars // 2)
    tail_chars = max(64, max_chars - head_chars)
    return cleaned[:head_chars].rstrip() + omitted_note + "\n\n" + cleaned[-tail_chars:].lstrip()


def render_context_bundle(bundle: ContextBundle) -> ContextBudgetResult:
    target = bundle.target_tokens or context_target_tokens(bundle.stage)
    hard = bundle.hard_tokens or context_hard_tokens(bundle.stage)
    section_tokens: dict[str, int] = {}
    notes: list[str] = []
    rendered_sections: list[str] = []
    compressed = False

    role_defaults = {
        "must_keep": max(1_000, int(target * 0.45)),
        "summarized": max(800, int(target * 0.25)),
        "reference_only": max(400, int(target * 0.08)),
    }
    role_seen: dict[str, int] = {"must_keep": 0, "summarized": 0, "reference_only": 0}

    for section in bundle.sections:
        role_seen[section.role] += 1
        max_tokens = section.max_tokens or role_defaults[section.role]
        if role_seen[section.role] > 1 and section.max_tokens is None:
            max_tokens = max(400, max_tokens // role_seen[section.role])

        content = _render_section_content(section)
        original_tokens = estimate_text_tokens(content)
        mode: Literal["head", "tail", "middle"] = "middle"
        if section.role == "reference_only":
            mode = "head"
        if "failure" in section.title.lower():
            mode = "tail"
        compacted = compact_text(content, max_tokens, mode=mode)
        tokens = estimate_text_tokens(compacted)
        section_tokens[section.title] = tokens
        if tokens < original_tokens:
            compressed = True
            notes.append(f"{section.title}: compacted from ~{original_tokens} to ~{tokens} tokens.")
        rendered_sections.extend([f"## {section.title}", compacted])

    rendered = "\n\n".join(part for part in rendered_sections if part.strip()).strip()
    estimated = estimate_text_tokens(rendered)
    if estimated > hard:
        rendered = compact_text(rendered, hard, mode="middle")
        estimated = estimate_text_tokens(rendered)
        compressed = True
        notes.append(f"Full {bundle.stage} context compacted to hard budget ~{hard} tokens.")

    return ContextBudgetResult(
        rendered=rendered,
        estimated_tokens=estimated,
        target_tokens=target,
        hard_tokens=hard,
        compressed=compressed,
        section_tokens=section_tokens,
        notes=notes,
    )


def _render_section_content(section: ContextSection) -> str:
    parts = [section.content.strip()] if section.content.strip() else []
    if section.refs:
        parts.append("Artifact references:")
        for ref in section.refs:
            ref_parts = [f"- kind={ref.kind}"]
            if ref.path:
                ref_parts.append(f"path={ref.path}")
            if ref.summary:
                ref_parts.append(f"summary={ref.summary}")
            if ref.metadata:
                ref_parts.append("metadata=" + json.dumps(ref.metadata, ensure_ascii=False, sort_keys=True))
            parts.append("; ".join(ref_parts))
    return redact_sensitive_text("\n".join(parts).strip())


SECTION_ALIASES = {
    "test goal": "Test Goal",
    "page observations": "Page Observations",
    "preconditions and assumptions": "Preconditions and Assumptions",
    "generator-compatible action outline": "Generator-Compatible Action Outline",
    "assertions": "Assertions",
    "evidence to collect": "Evidence to Collect",
    "automation capability gaps": "Automation Capability Gaps",
    "risks and open questions": "Risks and Open Questions",
}
GENERATOR_PLAN_SECTIONS = {
    "Test Goal",
    "Preconditions and Assumptions",
    "Generator-Compatible Action Outline",
    "Assertions",
    "Automation Capability Gaps",
    "Risks and Open Questions",
}


def _canonical_heading(line: str) -> str | None:
    normalized = line.strip().strip("#").strip()
    normalized = re.sub(r"^\d+[\.)]\s*", "", normalized).strip()
    normalized = normalized.rstrip(":?").strip().lower()
    return SECTION_ALIASES.get(normalized)


def _split_markdown_sections(markdown: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, list[str]]] = []
    current_title = ""
    current_lines: list[str] = []
    for line in str(markdown or "").splitlines():
        title = _canonical_heading(line)
        if title:
            if current_title or current_lines:
                sections.append((current_title or "Context", current_lines))
            current_title = title
            current_lines = []
            continue
        current_lines.append(line)
    if current_title or current_lines:
        sections.append((current_title or "Context", current_lines))
    return [(title, "\n".join(lines).strip()) for title, lines in sections]


def compact_plan_for_generator(approved_plan: str, *, max_tokens: int | None = None) -> str:
    sections = _split_markdown_sections(approved_plan)
    if not sections:
        return compact_text(approved_plan, max_tokens or 12_000)

    selected = [(title, body) for title, body in sections if title in GENERATOR_PLAN_SECTIONS]
    if not selected:
        return compact_text(approved_plan, max_tokens or 12_000)

    rendered = "\n\n".join(f"## {title}\n{body}".strip() for title, body in selected if body.strip())
    # Planner uses Playwright MCP browser_* tools for observation, while
    # Generator consumes only Action DSL.  Remove observation-only tool names
    # from the executable contract so a model cannot copy browser_navigate or
    # browser_snapshot into a DSL action.  Runner already opens Initial URL and
    # snapshots are evidence, not executable business steps.
    rendered = re.sub(
        r"(?im)^.*\bbrowser_navigate\b.*$",
        "- Initial URL navigation is provided by Runner and is not an Action DSL step.",
        rendered,
    )
    rendered = re.sub(
        r"(?im)^.*\bbrowser_snapshot\b.*$",
        "- Planner snapshot evidence is observational and is not an Action DSL step.",
        rendered,
    )
    if any(title == "Page Observations" for title, _ in sections):
        rendered += (
            "\n\n[Page Observations omitted from Generator prompt; "
            "use the Action Outline as the executable contract.]"
        )
    if any(title == "Evidence to Collect" for title, _ in sections):
        rendered += (
            "\n[Evidence details omitted from Generator prompt except where requested "
            "as Action Outline screenshot steps.]"
        )
    return compact_text(rendered, max_tokens or 12_000)


def compact_setup_context(setup_context: str, *, max_tokens: int = 4_000) -> str:
    lines: list[str] = []
    keep_markers = (
        "asset",
        "route",
        "checkpoint",
        "visible",
        "url",
        "runner",
        "action dsl",
        "start",
        "end",
        "title",
        "id",
    )
    for raw_line in str(setup_context or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(marker in line.lower() for marker in keep_markers):
            lines.append(line)
        if len(lines) >= 80:
            break
    summary = "\n".join(lines) if lines else setup_context
    return compact_text(summary, max_tokens)


def compact_previous_output(text: str, *, max_tokens: int = 2_000) -> str:
    return compact_text(text, max_tokens, mode="middle")


def compact_recovery_dossier(
    dossier: Any,
    *,
    max_tokens: int = 18_000,
) -> str:
    """Render recovery evidence while keeping routing and progress keys visible."""

    if dossier is None:
        return ""
    if hasattr(dossier, "model_dump"):
        payload = dossier.model_dump(mode="json", exclude_none=True)
    elif isinstance(dossier, dict):
        payload = dict(dossier)
    else:
        return ""
    if not any(value not in (None, "", [], {}) for value in payload.values()):
        return ""

    latest_evidence = list(payload.get("latest_evidence") or [])
    proposal_rejections = list(payload.get("proposal_rejections") or [])
    failure_context = "\n".join(
        str(value or "")
        for value in (
            payload.get("latest_failure_summary"),
            *latest_evidence,
            *proposal_rejections,
        )
    )
    previous_code = compact_generated_code(
        str(payload.get("previous_candidate_code") or ""),
        failure_context,
        max_tokens=2_000,
    )
    previous_dsl = compact_text(
        str(payload.get("previous_action_dsl") or ""),
        1_000,
        mode="middle",
    )
    failed_action = payload.get("failed_action") or {}
    if not isinstance(failed_action, dict):
        failed_action = {"value": failed_action}
    failed_action_text = compact_text(
        json.dumps(failed_action, ensure_ascii=False, sort_keys=True, default=str),
        400,
        mode="middle",
    )

    compact_payload = {
        "attemptNumber": payload.get("attempt_number", 0),
        "latestFailure": {
            "summary": compact_text(
                str(payload.get("latest_failure_summary") or ""),
                500,
                mode="middle",
            ),
            "stage": str(payload.get("latest_failure_stage") or ""),
            "type": str(payload.get("latest_failure_type") or ""),
            "category": str(payload.get("latest_failure_category") or ""),
            "fingerprint": str(payload.get("latest_failure_fingerprint") or ""),
        },
        "failedAction": {
            "index": payload.get("failed_action_index"),
            "action": failed_action_text,
        },
        "latestEvidence": [
            compact_text(str(item), 100, mode="middle")
            for item in latest_evidence[-6:]
            if str(item).strip()
        ],
        "previousCandidate": {
            "fingerprint": str(payload.get("previous_candidate_fingerprint") or ""),
            "behaviorFingerprint": str(payload.get("previous_behavior_fingerprint") or ""),
            "actionDsl": previous_dsl,
            "code": previous_code,
        },
        "attemptedOwners": [
            str(item)
            for item in list(payload.get("attempted_owners") or [])[-20:]
            if str(item).strip()
        ],
        "attemptedStrategies": [
            compact_text(str(item), 50)
            for item in list(payload.get("attempted_strategies") or [])[-12:]
            if str(item).strip()
        ],
        "proposalRejections": [
            compact_text(str(item), 80, mode="middle")
            for item in proposal_rejections[-8:]
            if str(item).strip()
        ],
        "latestProgressDelta": [
            compact_text(str(item), 60)
            for item in list(payload.get("latest_progress_delta") or [])[-8:]
            if str(item).strip()
        ],
    }
    rendered = json.dumps(compact_payload, ensure_ascii=False, indent=2, default=str)
    return compact_text(rendered, max_tokens, mode="middle")


def compact_generated_code(code: str, failure_context: str = "", *, max_tokens: int = 16_000) -> str:
    code = str(code or "")
    if estimate_text_tokens(code) <= max_tokens:
        return redact_sensitive_text(code)

    imports: list[str] = []
    body_lines = code.splitlines()
    for line in body_lines[:80]:
        if line.strip().startswith("import "):
            imports.append(line)

    interesting_terms = _failure_terms(failure_context)
    windows: list[str] = []
    for index, line in enumerate(body_lines):
        if any(term and term.lower() in line.lower() for term in interesting_terms):
            start = max(0, index - 12)
            end = min(len(body_lines), index + 18)
            windows.append("\n".join(body_lines[start:end]))
            if len(windows) >= 4:
                break

    if not windows:
        windows.append(compact_text(code, max_tokens - 1_000, mode="middle"))

    rendered = "\n".join(
        [
            "// Complete generated code is omitted from the LLM prompt when over budget.",
            "// Imports:",
            *imports[:30],
            "",
            "// Relevant code excerpts:",
            "\n\n// ... excerpt ...\n\n".join(windows),
        ]
    )
    return compact_text(rendered, max_tokens, mode="middle")


def _failure_terms(failure_context: str) -> list[str]:
    terms: list[str] = []
    for pattern in (
        r"at\s+([A-Za-z_][\w$]*)",
        r"\b([A-Za-z_][\w$]*(?:WithFields|MenuItem|SidebarItem|Modal|Text|Screenshot))\b",
        r"`([^`]{3,80})`",
        r"'([^']{3,80})'",
        r'"([^"]{3,80})"',
    ):
        for match in re.finditer(pattern, failure_context or ""):
            value = match.group(1).strip()
            if value and value not in terms:
                terms.append(value)
            if len(terms) >= 12:
                return terms
    return terms


def compact_runner_failure(result_or_text: Any, *, max_tokens: int = 10_000) -> str:
    if isinstance(result_or_text, str):
        return _compact_failure_text(result_or_text, max_tokens=max_tokens)

    result = result_or_text
    parts = [
        f"Runner success: {getattr(result, 'success', '')}",
        f"Runner exit code: {getattr(result, 'exit_code', '')}",
        "",
        "Runner summary:",
        str(getattr(result, "summary", "") or ""),
    ]
    error = str(getattr(result, "error", "") or "")
    if error:
        parts.extend(["", "Runner error:", error])
    stdout = str(getattr(result, "stdout", "") or "")
    stderr = str(getattr(result, "stderr", "") or "")
    if stdout:
        parts.extend(["", "Runner stdout tail:", compact_text(stdout, 1_500, mode="tail")])
    if stderr:
        parts.extend(["", "Runner stderr tail:", compact_text(stderr, 1_500, mode="tail")])

    paths = list(getattr(result, "error_context_paths", []) or [])
    screenshots = list(getattr(result, "screenshots", []) or [])
    traces = list(getattr(result, "trace_paths", []) or [])
    if paths:
        parts.extend(["", "Playwright error context files:", *[f"- {item}" for item in paths[:5]]])
    if screenshots:
        parts.extend(["", "Screenshot evidence:", *[f"- {item}" for item in screenshots[:5]]])
    if traces:
        parts.extend(["", "Trace evidence:", *[f"- {item}" for item in traces[:5]]])

    context_texts = list(getattr(result, "error_context_texts", []) or [])
    for index, text in enumerate(context_texts[:2], start=1):
        parts.extend(["", f"Playwright error context {index} summary:", compact_text(str(text), 2_000, mode="tail")])

    return compact_text("\n".join(parts), max_tokens, mode="tail")


def _compact_failure_text(text: str, *, max_tokens: int) -> str:
    important_lines: list[str] = []
    markers = (
        "error",
        "failed",
        "timeout",
        "timed out",
        "strict mode",
        "locator",
        "expect",
        "stack",
        "call log",
        "screenshot",
        "trace",
        "playwright",
        "runner summary",
        "first failing",
    )
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(marker in stripped.lower() for marker in markers):
            important_lines.append(stripped)
        if len(important_lines) >= 120:
            break
    summary = "\n".join(important_lines) if important_lines else text
    return compact_text(summary, max_tokens, mode="tail")


def build_planner_context(
    *,
    raw_prompt: str,
    stage: str = "planner",
    target_tokens: int | None = None,
) -> ContextBudgetResult:
    return ContextBundle(
        stage=stage,
        target_tokens=target_tokens,
        sections=[
            ContextSection(
                title="Planner Request",
                content=raw_prompt,
                role="must_keep",
                max_tokens=target_tokens or context_target_tokens(stage),
            )
        ],
    ).render()


def build_generator_context(
    *,
    task: Any,
    approved_plan: str,
    setup_context: str = "",
    generation_context: str = "",
    capability_context: str = "",
    recovery_dossier: Any = None,
    target_tokens: int | None = None,
) -> ContextBudgetResult:
    pinned_generation_context = redact_sensitive_text(generation_context.strip())
    sections = [
        ContextSection(
            title="Generator Goal",
            content="\n".join(
                [
                    f"Initial URL: {getattr(task, 'initial_url', '') or ''}",
                    f"Original user goal: {str(getattr(task, 'instruction', '') or '').strip()}",
                ]
            ),
            role="must_keep",
            max_tokens=4_000,
        )
    ]
    if pinned_generation_context:
        sections.append(
            ContextSection(
                title="Direct-Parent Case Versions",
                content=pinned_generation_context,
                role="must_keep",
                # render_platform_generation_context already removes the shared
                # self-contained helper bundle.  Keep the remaining definition,
                # hashes, steps, and compact case body within a bounded share of
                # the Generator prompt instead of expanding the whole budget to
                # match one historical source file.
                max_tokens=14_000,
            )
        )
    if setup_context.strip():
        sections.append(
            ContextSection(
                title="Verified Setup Context Summary",
                content=(
                    compact_setup_context(setup_context)
                    + "\n\nThe system will prepend verified setup Action DSL deterministically. "
                    "Generate only the case-specific terminal Action DSL."
                ),
                role="summarized",
                max_tokens=5_000,
            )
        )
    rendered_recovery_dossier = compact_recovery_dossier(recovery_dossier)
    if rendered_recovery_dossier:
        sections.append(
            ContextSection(
                title="Recovery Dossier - Latest Evidence and Progress Constraints",
                content=(
                    "This dossier contains the latest failure evidence and prior no-progress attempts.\n"
                    "Generate one materially different Action DSL proposal targeted at the latest failure.\n"
                    "Do not repeat a previous candidate or attempted strategy unless the latest evidence shows a concrete progress delta.\n"
                    "The original user goal and approved business expectations remain authoritative; do not weaken, delete, or invent them.\n"
                    "Use only evidence present in the dossier, Requirement, approved plan, or current platform context; do not invent site-specific facts.\n\n"
                    + rendered_recovery_dossier
                ),
                role="must_keep",
                max_tokens=18_000,
            )
        )
    sections.extend(
        [
            ContextSection(
                title="Approved Plan Executable Contract",
                content=compact_plan_for_generator(approved_plan),
                role="must_keep",
                max_tokens=18_000,
            ),
            ContextSection(
                title="Capability Contract",
                content=capability_context,
                role="summarized",
                max_tokens=12_000,
            ),
        ]
    )
    return ContextBundle(
        stage="generator",
        sections=sections,
        target_tokens=target_tokens,
    ).render()


def build_healer_context(
    *,
    task: Any,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    helper_contract: str,
    repair_hints: list[str] | None = None,
    target_tokens: int | None = None,
) -> ContextBudgetResult:
    sections = [
        ContextSection(
            title="Healer Goal",
            content="\n".join(
                [
                    f"Initial URL: {getattr(task, 'initial_url', '') or ''}",
                    f"Original user goal: {str(getattr(task, 'instruction', '') or '').strip()}",
                ]
            ),
            role="must_keep",
            max_tokens=4_000,
        ),
        ContextSection(
            title="Approved Plan Summary",
            content=compact_plan_for_generator(approved_plan, max_tokens=10_000),
            role="summarized",
            max_tokens=12_000,
        ),
    ]
    if action_dsl.strip():
        sections.append(
            ContextSection(
                title="Validated Action DSL Summary",
                content=compact_text(action_dsl, 8_000),
                role="summarized",
                max_tokens=8_000,
            )
        )
    sections.extend(
        [
            ContextSection(
                title="Generated Playwright Test Excerpt",
                content=f"```ts\n{compact_generated_code(generated_code, failure_context)}\n```",
                role="summarized",
                max_tokens=18_000,
            ),
            ContextSection(
                title="Shared Helper Contracts",
                content=helper_contract,
                role="must_keep",
                max_tokens=8_000,
            ),
        ]
    )
    if repair_hints:
        sections.append(
            ContextSection(
                title="Healer Repair Hints",
                content="\n".join(f"- {hint}" for hint in repair_hints),
                role="must_keep",
                max_tokens=4_000,
            )
        )
    sections.append(
        ContextSection(
            title="Failure Context Summary",
            content=compact_runner_failure(failure_context, max_tokens=12_000),
            role="must_keep",
            max_tokens=14_000,
        )
    )
    return ContextBundle(stage="healer", sections=sections, target_tokens=target_tokens).render()


def context_budget_step(prefix: str, result: ContextBudgetResult) -> str:
    status = "compacted" if result.compressed else "within budget"
    return (
        f"{prefix} context budget {status}: ~{result.estimated_tokens} tokens "
        f"(target {result.target_tokens}, hard {result.hard_tokens})."
    )
