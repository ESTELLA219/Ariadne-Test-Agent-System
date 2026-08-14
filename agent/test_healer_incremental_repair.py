from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.healer import _candidate_progress_error, heal_generated_test
from agent.healer_strategy import (
    repair_progress_from_history,
    repair_progress_hints,
)
from agent.schemas import (
    HealingActivePage,
    HealingFailure,
    HealingGeneratedArtifacts,
    HealingInput,
    HealingPlannerContext,
    HealingRequirement,
    HealingRuntimeEvidence,
    RepairAttempt,
    TestTask,
)


ORIGINAL_CODE = """import { test, expect } from '@playwright/test';
import { clickTextAndMaybeSwitchPage } from '../helpers';
test('candidate', async ({ page }) => {
  await page.goto('https://example.test');
  let activePage = page;
  activePage = await clickTextAndMaybeSwitchPage(activePage, 'Open A');
  await expect(activePage).toHaveTitle(/Old records/);
});"""


def _candidate(*, target: str, title: str) -> str:
    return f"""import {{ test, expect }} from '@playwright/test';
import {{ clickTextAndMaybeSwitchPage }} from '../helpers';
test('candidate', async ({{ page }}) => {{
  await page.goto('https://example.test');
  let activePage = page;
  activePage = await clickTextAndMaybeSwitchPage(activePage, '{target}');
  await expect(activePage).toHaveTitle(/{title}/);
}});"""


def _healing_input(*, history: list[RepairAttempt]) -> HealingInput:
    return HealingInput(
        requirement=HealingRequirement(rawText="Open the requested record."),
        plannerContext=HealingPlannerContext(
            markdownPlan="# Plan\n\nOpen the requested record.",
            failedStepIndex=-1,
        ),
        generatedArtifacts=HealingGeneratedArtifacts(
            dsl={},
            playwrightCode=ORIGINAL_CODE,
            codeLocation="generated.spec.ts:6",
        ),
        failure=HealingFailure(
            type="LOCATOR_WRONG_CANDIDATE",
            stage="clickTextAndMaybeSwitchPage",
            message="The visible control did not match the requested target.",
            fingerprint="failure-current",
        ),
        activePage=HealingActivePage(
            url="https://example.test/records",
            title="Records",
            accessibilitySnapshot='- button "Open A"\n- button "Open B"',
        ),
        runtimeEvidence=HealingRuntimeEvidence(),
        repairHistory=history,
    )


class _SequenceModel:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.messages: list[list[object]] = []

    async def ainvoke(self, messages):  # noqa: ANN001 - LangChain-compatible test double.
        self.messages.append(messages)
        return AIMessage(content=self.outputs.pop(0))


class HealerIncrementalRepairTests(unittest.TestCase):
    def test_runner_verified_history_selects_next_layer_for_same_failure(self) -> None:
        healing_input = _healing_input(
            history=[
                RepairAttempt(
                    attempt=1,
                    failureFingerprint="failure-before",
                    strategy="dsl_parameters",
                    runnerSuccess=False,
                    resultFingerprint="failure-current",
                    patchFingerprint="patch-one",
                ),
                # An unrelated prior failure must not force escalation.
                RepairAttempt(
                    attempt=2,
                    failureFingerprint="other-failure",
                    strategy="local_typescript",
                    runnerSuccess=False,
                    resultFingerprint="other-failure",
                    patchFingerprint="patch-other",
                ),
            ]
        )

        progress = repair_progress_from_history(healing_input)

        self.assertEqual(("dsl_parameters",), progress.failed_layers)
        self.assertEqual((1,), progress.failed_attempts)
        self.assertEqual("helper_parameters", progress.minimum_layer)
        self.assertIn("must use at least `helper_parameters`", "\n".join(repair_progress_hints(progress)))

    def test_interaction_failure_rejects_assertion_only_proposal(self) -> None:
        error = _candidate_progress_error(
            _candidate(target="Open A", title="New records"),
            original_code=ORIGINAL_CODE,
            healing_input=_healing_input(history=[]),
            prior_proposals=[],
            require_behavior_delta=True,
        )

        self.assertIsNotNone(error)
        self.assertIn("NO_BEHAVIOR_DELTA", str(error))

    def test_rejected_proposal_escalates_with_history_and_accepts_real_delta(self) -> None:
        assertion_only = _candidate(target="Open A", title="New records")
        interaction_delta = _candidate(target="Open B", title="New records")
        model = _SequenceModel(
            [
                f"Diagnosis: assertion mismatch\n```typescript\n{assertion_only}\n```\nFix summary: changed assertion",
                f"Diagnosis: wrong semantic target\n```typescript\n{interaction_delta}\n```\nFix summary: changed the interaction target from current evidence",
            ]
        )
        healing_input = _healing_input(
            history=[
                RepairAttempt(
                    attempt=1,
                    failureFingerprint="failure-before",
                    strategy="dsl_parameters",
                    runnerSuccess=False,
                    resultFingerprint="failure-current",
                    patchFingerprint="patch-one",
                )
            ]
        )

        with patch("agent.graph._create_model", return_value=model):
            result = asyncio.run(
                heal_generated_test(
                    task=TestTask(
                        instruction="Open the requested record.",
                        initial_url="https://example.test",
                        llm_provider="openai",
                        llm_model="test-model",
                    ),
                    approved_plan="# Plan\n\nOpen the requested record.",
                    generated_code=ORIGINAL_CODE,
                    failure_context='AGENT_RUNNER_DIAGNOSTIC: {"failure_type":"LOCATOR_WRONG_CANDIDATE"}',
                    provider_id="openai",
                    model_name="test-model",
                    healing_input=healing_input,
                )
            )

        self.assertTrue(result.success)
        self.assertEqual(interaction_delta, result.healed_code)
        self.assertEqual("verified_alias_or_capability", result.repair_layer)
        self.assertEqual(2, len(model.messages))
        retry_prompt = str(model.messages[1][-1].content)
        self.assertIn("NO_BEHAVIOR_DELTA", retry_prompt)
        self.assertIn("verified_alias_or_capability", retry_prompt)
        self.assertIn("executed attempts 1", retry_prompt)


if __name__ == "__main__":
    unittest.main()
