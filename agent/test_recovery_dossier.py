from __future__ import annotations

import inspect
import unittest

from agent.context_budget import compact_recovery_dossier, estimate_text_tokens
from agent.generator import _build_generator_message, _build_repair_message, generate_playwright_test
from agent.orchestrator import run_generator_agent
from agent.schemas import TestTask
from agent.service_schemas import GeneratorRequest, RecoveryDossier


class RecoveryDossierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.task = TestTask(
            instruction="Open the requested record and verify its current status.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        self.plan = """## Generator-Compatible Action Outline
- search_and_select the requested record
- expect_page_or_panel_contains the required status

## Assertions
- Preserve the required status assertion.
"""

    def test_generator_request_is_backward_compatible_without_dossier(self) -> None:
        request = GeneratorRequest(instruction="Verify a page.")

        self.assertIsNone(request.recovery_dossier)
        prompt = _build_generator_message(self.task, self.plan)
        self.assertNotIn("Recovery Dossier - Latest Evidence", prompt)

    def test_dossier_accepts_structured_latest_failure_and_progress_history(self) -> None:
        request = GeneratorRequest(
            instruction="Verify a page.",
            recovery_dossier={
                "attempt_number": 4,
                "latest_failure_summary": "The expected result entry remained visible but was not selected.",
                "latest_failure_stage": "runner",
                "latest_failure_type": "POSTCONDITION_FAILED",
                "latest_failure_category": "action_outcome_oracle_gap",
                "latest_failure_fingerprint": "failure-fp-4",
                "failed_action_index": 2,
                "failed_action": {"action": "search_and_select", "resultText": "requested record"},
                "latest_evidence": ["currentUrl=https://example.test/results", "selected=false"],
                "previous_candidate_code": "await searchAndSelectResult(activePage, 'query', 'requested record');",
                "previous_action_dsl": '{"steps":[{"action":"search_and_select"}]}',
                "previous_candidate_fingerprint": "code-fp-3",
                "previous_behavior_fingerprint": "behavior-fp-3",
                "attempted_owners": ["generator", "healer", "generator"],
                "attempted_strategies": ["add result selection", "repair target scope"],
                "proposal_rejections": ["Equivalent candidate code already failed."],
                "latest_progress_delta": ["Failure moved from locator resolution to postcondition."],
            },
        )

        dossier = request.recovery_dossier
        self.assertIsInstance(dossier, RecoveryDossier)
        assert dossier is not None
        self.assertEqual("failure-fp-4", dossier.latest_failure_fingerprint)
        self.assertEqual(2, dossier.failed_action_index)
        self.assertEqual(["generator", "healer", "generator"], dossier.attempted_owners)

    def test_generator_prompt_pins_latest_evidence_and_no_progress_constraints(self) -> None:
        dossier = RecoveryDossier(
            attempt_number=5,
            latest_failure_summary="Runner failed at the current target.",
            latest_failure_stage="runner",
            latest_failure_type="LOCATOR_WRONG_CANDIDATE",
            latest_failure_category="locator_resolution",
            latest_failure_fingerprint="latest-failure-5",
            failed_action_index=3,
            failed_action={"action": "click_text", "text": "dynamic target"},
            latest_evidence=["role=button name=dynamic target", "candidateCount=2"],
            previous_candidate_code="await clickTextAndMaybeSwitchPage(activePage, 'dynamic target');",
            previous_action_dsl='{"steps":[{"action":"click_text","text":"dynamic target"}]}',
            previous_candidate_fingerprint="previous-code-fp",
            previous_behavior_fingerprint="previous-behavior-fp",
            attempted_owners=["generator", "healer"],
            attempted_strategies=["global text click", "role-scoped click"],
            proposal_rejections=["Equivalent behavior fingerprint already failed."],
            latest_progress_delta=["A second visible candidate was observed."],
        )

        prompt = _build_generator_message(
            self.task,
            self.plan,
            recovery_dossier=dossier,
        )

        self.assertIn("Recovery Dossier - Latest Evidence and Progress Constraints", prompt)
        self.assertIn("latest-failure-5", prompt)
        self.assertIn("LOCATOR_WRONG_CANDIDATE", prompt)
        self.assertIn("previous-code-fp", prompt)
        self.assertIn("role-scoped click", prompt)
        self.assertIn("Equivalent behavior fingerprint already failed", prompt)
        self.assertIn("A second visible candidate was observed", prompt)
        self.assertIn("Generate one materially different Action DSL proposal", prompt)
        self.assertIn("do not weaken, delete, or invent", prompt)

    def test_dossier_compaction_preserves_latest_keys_and_recent_history(self) -> None:
        dossier = RecoveryDossier(
            attempt_number=19,
            latest_failure_summary=("latest timeout evidence " * 3_000) + "LATEST_SUMMARY_TAIL",
            latest_failure_stage="runner",
            latest_failure_type="TIMEOUT",
            latest_failure_category="timing_or_page_state",
            latest_failure_fingerprint="latest-fingerprint-19",
            failed_action_index=8,
            failed_action={"action": "click_text", "noise": "x" * 40_000},
            latest_evidence=[f"evidence-{index} " + ("noise " * 1_000) for index in range(30)],
            previous_candidate_code="\n".join(
                ["import { test } from '@playwright/test';"]
                + [f"const noise{index} = '{'code-noise ' * 100}';" for index in range(800)]
                + ["await clickTextAndMaybeSwitchPage(activePage, 'latest timeout evidence');"]
            ),
            previous_action_dsl=("{\"steps\":[" + ("{\"action\":\"click_text\"}," * 4_000) + "]}"),
            attempted_owners=[f"owner-{index}" for index in range(40)],
            attempted_strategies=[f"strategy-{index} " + ("noise " * 500) for index in range(40)],
            proposal_rejections=[f"rejection-{index} " + ("noise " * 500) for index in range(30)],
            latest_progress_delta=[f"delta-{index} " + ("noise " * 500) for index in range(30)],
        )

        rendered = compact_recovery_dossier(dossier)

        self.assertIn("latest-fingerprint-19", rendered)
        self.assertIn('"stage": "runner"', rendered)
        self.assertIn('"type": "TIMEOUT"', rendered)
        self.assertIn('"index": 8', rendered)
        self.assertIn("owner-39", rendered)
        self.assertIn("strategy-39", rendered)
        self.assertIn("rejection-29", rendered)
        self.assertIn("delta-29", rendered)
        self.assertIn("previousCandidate", rendered)
        self.assertLessEqual(estimate_text_tokens(rendered), 18_000)

    def test_internal_generator_repair_prompt_keeps_outer_recovery_dossier(self) -> None:
        dossier = RecoveryDossier(
            latest_failure_stage="runner",
            latest_failure_type="POSTCONDITION_FAILED",
            latest_failure_fingerprint="outer-runner-failure",
            proposal_rejections=["The prior proposal failed schema validation."],
        )

        prompt = _build_repair_message(
            self.task,
            self.plan,
            "not valid json",
            "invalid Action DSL",
            recovery_dossier=dossier,
        )

        self.assertIn("outer-runner-failure", prompt)
        self.assertIn("The prior proposal failed schema validation", prompt)
        self.assertIn("invalid Action DSL", prompt)

    def test_public_generator_functions_accept_optional_dossier(self) -> None:
        self.assertIn("recovery_dossier", inspect.signature(generate_playwright_test).parameters)
        self.assertIn("recovery_dossier", inspect.signature(run_generator_agent).parameters)


if __name__ == "__main__":
    unittest.main()
