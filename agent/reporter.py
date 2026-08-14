"""Reporter Agent for turning unresolved failures into bug drafts."""

from __future__ import annotations

from .schemas import BugDraft, FailureContext, TestPlan, TestTask
from .safety import redact_sensitive_text


def create_bug_draft(task: TestTask, plan: TestPlan, failure: FailureContext) -> BugDraft:
    title_seed = plan.goal or task.instruction
    title = redact_sensitive_text(title_seed.strip())
    if len(title) > 80:
        title = title[:77] + "..."

    reproduction_steps = [step.action for step in plan.steps]
    evidence = list(failure.last_steps)
    if task.initial_url:
        evidence.insert(0, f"Initial URL: {task.initial_url}")

    return BugDraft(
        title=f"Automated test failure: {title}",
        reproduction_steps=reproduction_steps,
        actual_result=redact_sensitive_text(failure.summary),
        expected_result=plan.expected_result,
        evidence=evidence,
        severity="normal",
    )
