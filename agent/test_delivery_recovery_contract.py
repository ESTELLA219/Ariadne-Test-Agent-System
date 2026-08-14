from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.schemas import (
    FailureTriageResult,
    GeneratedTestResult,
    HealerRunResult,
    HealingOutcome,
    PlannerRunResult,
    RunnerFailureDiagnostic,
    RunnerResult,
)
from agent.service import (
    AgentService,
    _recovery_code_fingerprint,
    _recovery_failure_fingerprint,
    _recovery_strategy_id,
)
from agent.service import _platform_case_recovery_audit
from agent.service_schemas import (
    CaseState,
    FullAgentRunRequest,
    PlatformBatchCase,
    PlatformBatchRunRequest,
    PlatformGenerationContext,
)
from agent.search_contract import recovery_behavior_fingerprint, recovery_progress_fingerprint


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SERVICE_PATH = REPOSITORY_ROOT / "agent" / "service.py"
MCP_SERVER_PATH = REPOSITORY_ROOT / "agent" / "mcp_server.py"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function(tree: ast.AST, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"Expected function {name!r} in source tree")


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        candidate
        for candidate in ast.walk(node)
        if isinstance(candidate, ast.Call) and _call_name(candidate) == name
    ]


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def _is_true(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


class DeliveryRecoverySourceContractTests(unittest.TestCase):
    """Guard the delivery Full Auto path against nested/repeated execution.

    These tests intentionally inspect the orchestration source.  Executing the
    real workflow would require a model provider, MCP browser, and platform, and
    therefore could not deterministically prove that a forbidden nested branch
    is absent.  Runtime behavior of the small owner-normalization seam is tested
    separately below.
    """

    def test_execution_context_recovery_starts_with_state_then_full_rebuild(self) -> None:
        self.assertIn(
            "repair_wait_and_state_transition",
            _recovery_strategy_id("healer", "execution_context_recovery", 1),
        )
        self.assertIn(
            "regenerate_failed_action_from_evidence",
            _recovery_strategy_id("healer", "execution_context_recovery", 2),
        )

    def test_auto_entry_disables_outer_closed_loop_and_generator_live_runner(self) -> None:
        function = _function(_parse(MCP_SERVER_PATH), "start_auto_agent_run")
        calls = _calls(function, "start_full_agent_run")
        self.assertEqual(1, len(calls), "Auto should delegate through one Full Agent entry")

        call = calls[0]
        self.assertFalse(
            _is_true(_keyword(call, "closed_loop_required")),
            "Formal Auto must not turn the legacy outer Closed Loop back on",
        )
        self.assertTrue(
            _is_false(_keyword(call, "generator_live_verify")),
            "Formal Auto Generator must only produce a candidate; Local Runner owns execution",
        )

    def test_platform_batch_child_disables_outer_closed_loop_and_generator_live_runner(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_platform_batch_job")
        request_calls = _calls(function, "FullAgentRunRequest")
        self.assertEqual(1, len(request_calls), "Each platform batch child should use one request constructor")

        call = request_calls[0]
        self.assertFalse(
            _is_true(_keyword(call, "closed_loop_required")),
            "Platform Full Auto must not restart Planner/Generator through the outer Closed Loop",
        )
        live_verify = _keyword(call, "generator_live_verify")
        self.assertTrue(
            live_verify is None or _is_false(live_verify),
            "Platform Full Auto must not run a Generator-owned browser verification",
        )
        auto_heal = _keyword(call, "auto_heal")
        self.assertIsInstance(auto_heal, ast.Attribute)
        self.assertEqual("request", getattr(getattr(auto_heal, "value", None), "id", ""))
        self.assertEqual("auto_heal", getattr(auto_heal, "attr", ""))
        propagated = {
            "auto_recovery_max_cycles": "auto_recovery_max_cycles",
            "recovery_max_proposals_per_failure": "recovery_max_proposals_per_failure",
            "recovery_max_stagnant_failures": "recovery_max_stagnant_failures",
            "closed_loop_max_elapsed_seconds": "recovery_max_elapsed_seconds",
        }
        for target_field, batch_field in propagated.items():
            value = _keyword(call, target_field)
            self.assertIsInstance(value, ast.Attribute)
            self.assertEqual("request", getattr(getattr(value, "value", None), "id", ""))
            self.assertEqual(batch_field, getattr(value, "attr", ""))
        unknown_policy = _keyword(call, "unknown_failure_policy")
        self.assertIsInstance(unknown_policy, ast.BoolOp)
        self.assertIn(
            "single_diagnostic_heal",
            [
                value.value
                for value in ast.walk(unknown_policy)
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            ],
        )

    def test_full_auto_defaults_to_generator_without_live_verification(self) -> None:
        request = FullAgentRunRequest(instruction="Verify the current requirement.")
        self.assertFalse(
            request.generator_live_verify,
            "Full Auto defaults must keep Generator generation-only",
        )

    def test_recovery_generator_never_enables_its_internal_runner(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_full_agent_runner_with_heal")
        generator_requests = _calls(function, "GeneratorRequest")
        self.assertGreater(len(generator_requests), 0, "Recovery should still be able to compile a new candidate")
        for call in generator_requests:
            self.assertFalse(
                _is_true(_keyword(call, "verify_with_runner")),
                f"Recovery GeneratorRequest at line {call.lineno} enables a duplicate full Runner",
            )

    def test_recovery_uses_one_runner_candidate_loop(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_full_agent_runner_with_heal")
        runner_loops = [
            node
            for node in ast.walk(function)
            if isinstance(node, (ast.For, ast.While))
            and _calls(node, "run_recovery_runner")
        ]
        self.assertEqual(
            1,
            len(runner_loops),
            "Full Auto must have one authoritative Runner candidate loop",
        )

        loop = runner_loops[0]
        names = {node.id for node in ast.walk(loop) if isinstance(node, ast.Name)}
        self.assertIn(
            "candidate_budget",
            names,
            "The unified loop must honor the configured success-first Runner candidate budget",
        )
        self.assertEqual(
            1,
            len(_calls(loop, "run_recovery_runner")),
            "Every accepted recovery candidate must pass through one shared Local Runner call site",
        )
        self.assertGreaterEqual(
            len(_calls(loop, "triage_runner_failure")),
            1,
            "The latest Runner failure must be re-triaged inside every recovery iteration",
        )

        runner_line = _calls(loop, "run_recovery_runner")[0].lineno
        triage_line = min(call.lineno for call in _calls(loop, "triage_runner_failure"))
        owner_agent_lines = [
            call.lineno
            for name in ("run_planner", "run_generator", "run_healer")
            for call in _calls(loop, name)
        ]
        self.assertTrue(owner_agent_lines, "The recovery loop must route to a recovery owner")
        self.assertLess(
            runner_line,
            triage_line,
            "Each Local Runner failure must be captured before it is triaged",
        )
        self.assertLess(
            triage_line,
            min(owner_agent_lines),
            "Triage of the latest failure must happen before selecting/running the next recovery owner",
        )

    def test_full_auto_item_has_no_outer_retry_loop(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_full_agent_item")
        once_calls = _calls(function, "_run_full_agent_item_once")
        self.assertEqual(1, len(once_calls), "Full Auto must enter its staged workflow exactly once")
        for loop in (node for node in ast.walk(function) if isinstance(node, (ast.For, ast.While))):
            self.assertFalse(
                _calls(loop, "_run_full_agent_item_once"),
                "The legacy outer Closed Loop must not wrap the Full Auto item",
            )

    def test_initial_planner_and_generator_stages_have_no_inner_agent_retry_loop(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_full_agent_item_once")
        for loop in (node for node in ast.walk(function) if isinstance(node, (ast.For, ast.While))):
            self.assertFalse(
                _calls(loop, "run_planner") or _calls(loop, "run_generator"),
                "Initial Planner/Generator stages must not hide another recovery loop before Candidate #1",
            )

    def test_duplicate_code_and_repeated_behavior_proposals_are_rejected_before_runner(self) -> None:
        function = _function(_parse(SERVICE_PATH), "_run_full_agent_runner_with_heal")
        recovery_loops = [
            node
            for node in ast.walk(function)
            if isinstance(node, (ast.For, ast.While)) and _calls(node, "run_recovery_runner")
        ]
        self.assertEqual(1, len(recovery_loops), "Expected the single candidate recovery loop")
        loop = recovery_loops[0]

        runner_line = _calls(loop, "run_recovery_runner")[0].lineno
        code_fingerprints = _calls(loop, "_recovery_code_fingerprint")
        behavior_fingerprints = _calls(loop, "recovery_behavior_fingerprint")
        membership_guards = [
            node
            for node in ast.walk(loop)
            if isinstance(node, ast.Compare) and any(isinstance(op, ast.In) for op in node.ops)
        ]

        self.assertTrue(
            code_fingerprints and min(call.lineno for call in code_fingerprints) < runner_line,
            "Candidate code must be fingerprinted before Runner",
        )
        self.assertGreaterEqual(
            len([guard for guard in membership_guards if guard.lineno < runner_line]),
            1,
            "An exact-code duplicate must be rejected before Runner",
        )

        loop_names = {node.id for node in ast.walk(loop) if isinstance(node, ast.Name)}
        self.assertIn(
            "seen_strategy_keys",
            loop_names,
            "The loop must remember failure + behavior + owner strategies that already failed",
        )
        self.assertIn(
            "proposal_rejections",
            loop_names,
            "Rejected proposals must be audited without consuming a Runner candidate",
        )
        self.assertIn(
            "proposal_attempts",
            loop_names,
            "Each owner proposal must be audited separately from Runner executions",
        )
        self.assertIn(
            "_runner_failure_type",
            {_call_name(call) for call in ast.walk(loop) if isinstance(call, ast.Call)},
            "Strategy deduplication must use the latest structured Runner failure type",
        )
        strategy_guards = [
            guard
            for guard in membership_guards
            if any(isinstance(node, ast.Name) and node.id == "strategy_key" for node in ast.walk(guard))
        ]
        self.assertEqual(
            1,
            len(strategy_guards),
            "The same failure + behavior + recovery strategy must be rejected before Runner",
        )


class DeliveryRecoveryOwnerContractTests(unittest.TestCase):
    def test_platform_compact_audit_preserves_success_first_metrics(self) -> None:
        audit = _platform_case_recovery_audit(
            {
                "items": [
                    {
                        "final_success": True,
                        "proposal_attempts": [{"proposal": 1, "accepted": True}],
                        "proposal_rejections": [{"reason": "duplicate", "runner_consumed": False}],
                        "runner_candidate_count": 2,
                        "recovery_elapsed_seconds": 3.5,
                    }
                ]
            }
        )
        self.assertEqual(2, audit["runner_candidate_count"])
        self.assertEqual(3.5, audit["recovery_elapsed_seconds"])
        self.assertEqual(1, len(audit["proposal_attempts"]))
        self.assertEqual(1, len(audit["proposal_rejections"]))

    def test_progress_fingerprint_is_failure_category_specific(self) -> None:
        title_oracle = (
            "test('candidate', async ({ page }) => { "
            "await page.getByRole('button', { name: 'Open A' }).click(); "
            "await expect(page).toHaveTitle(/Records/); });"
        )
        url_oracle = (
            "test('candidate', async ({ page }) => { "
            "await page.getByRole('button', { name: 'Open A' }).click(); "
            "await expect(page).toHaveURL(/records/); });"
        )
        self.assertEqual(
            recovery_progress_fingerprint(title_oracle, category="locator_gap"),
            recovery_progress_fingerprint(url_oracle, category="locator_gap"),
            "Locator recovery must change interaction behavior, not only assertions",
        )
        self.assertNotEqual(
            recovery_progress_fingerprint(title_oracle, category="assertion_or_oracle_gap"),
            recovery_progress_fingerprint(url_oracle, category="assertion_or_oracle_gap"),
            "Oracle recovery must be allowed to change the assertion mechanism",
        )

    def test_success_first_defaults_allow_deeper_recovery_than_three_candidates(self) -> None:
        request = FullAgentRunRequest(instruction="Verify the current requirement.")
        self.assertEqual(50, request.auto_recovery_max_cycles)
        self.assertGreater(request.auto_recovery_max_cycles, 3)
        self.assertEqual(20, request.recovery_max_proposals_per_failure)
        self.assertEqual(50, request.recovery_max_stagnant_failures)
        self.assertEqual(43200, request.closed_loop_max_elapsed_seconds)
        self.assertEqual("single_diagnostic_heal", request.unknown_failure_policy)

        deepest = FullAgentRunRequest(
            instruction="Verify the current requirement.",
            auto_recovery_max_cycles=50,
            recovery_max_proposals_per_failure=20,
            closed_loop_max_elapsed_seconds=43200,
        )
        self.assertEqual(50, deepest.auto_recovery_max_cycles)
        self.assertEqual(20, deepest.recovery_max_proposals_per_failure)
        self.assertEqual(50, deepest.recovery_max_stagnant_failures)
        self.assertEqual(43200, deepest.closed_loop_max_elapsed_seconds)
        with self.assertRaises(ValueError):
            FullAgentRunRequest(
                instruction="Verify the current requirement.",
                auto_recovery_max_cycles=51,
            )
        with self.assertRaises(ValueError):
            FullAgentRunRequest(
                instruction="Verify the current requirement.",
                recovery_max_proposals_per_failure=21,
            )

        platform = PlatformBatchRunRequest(
            cases=[PlatformBatchCase(platform_case_id="case-1", instruction="Verify it.")]
        )
        self.assertEqual(50, platform.auto_recovery_max_cycles)
        self.assertEqual(20, platform.recovery_max_proposals_per_failure)
        self.assertEqual(50, platform.recovery_max_stagnant_failures)
        self.assertEqual("single_diagnostic_heal", platform.unknown_failure_policy)

    def _owner(self, triage: FailureTriageResult) -> str:
        from agent.failure_triage import single_recovery_owner

        return single_recovery_owner(
            category=triage.category,
            recommended_owner=triage.recommended_owner,
            should_rerun_planner=triage.should_rerun_planner,
            should_rerun_generator=triage.should_rerun_generator,
            is_environment_blocker=triage.is_environment_blocker,
        )

    def test_owner_is_exactly_one_supported_value(self) -> None:
        samples = [
            FailureTriageResult(
                category="stale_observation",
                recommended_owner="planner_generator_healer",
                should_rerun_planner=True,
                should_rerun_generator=True,
            ),
            FailureTriageResult(
                category="dsl_contract_gap",
                recommended_owner="generator_healer",
                should_rerun_generator=True,
            ),
            FailureTriageResult(category="locator_gap", recommended_owner="healer"),
            FailureTriageResult(
                category="authentication_blocked",
                recommended_owner="environment",
                healer_allowed=False,
                is_environment_blocker=True,
            ),
        ]
        owners = [self._owner(item) for item in samples]
        self.assertEqual(["planner", "generator", "healer", "stop"], owners)
        self.assertTrue(set(owners) <= {"planner", "generator", "healer", "stop"})


class DeliveryRecoveryRuntimeContractTests(unittest.TestCase):
    CANDIDATE_1 = (
        "import { test } from '@playwright/test'; "
        "import { clickTextAndMaybeSwitchPage } from '../helpers'; "
        "test('candidate', async ({ page }) => { "
        "await clickTextAndMaybeSwitchPage(page, 'Open requested record A'); });"
    )
    CANDIDATE_2 = (
        "import { test } from '@playwright/test'; "
        "import { clickTextAndMaybeSwitchPage } from '../helpers'; "
        "test('candidate', async ({ page }) => { "
        "await clickTextAndMaybeSwitchPage(page, 'Open requested record B'); });"
    )
    CANDIDATE_3 = (
        "import { test } from '@playwright/test'; "
        "import { clickTextAndMaybeSwitchPage } from '../helpers'; "
        "test('candidate', async ({ page }) => { "
        "await clickTextAndMaybeSwitchPage(page, 'Open requested record C'); });"
    )
    CANDIDATE_4 = (
        "import { test } from '@playwright/test'; "
        "import { clickTextAndMaybeSwitchPage } from '../helpers'; "
        "test('candidate', async ({ page }) => { "
        "await clickTextAndMaybeSwitchPage(page, 'Open requested record D'); });"
    )
    CANDIDATE_5 = (
        "import { test } from '@playwright/test'; "
        "import { clickTextAndMaybeSwitchPage } from '../helpers'; "
        "test('candidate', async ({ page }) => { "
        "await clickTextAndMaybeSwitchPage(page, 'Open requested record E'); });"
    )
    ACTION_DSL = '{"steps":[{"action":"click_text","text":"Open requested record A"}]}'
    ACTION_DSL_2 = '{"steps":[{"action":"click_text","text":"Open requested record B"}]}'
    ACTION_DSL_3 = '{"steps":[{"action":"click_text","text":"Open requested record C"}]}'
    ACTION_DSL_4 = '{"steps":[{"action":"click_text","text":"Open requested record D"}]}'
    ACTION_DSL_5 = '{"steps":[{"action":"click_text","text":"Open requested record E"}]}'

    def setUp(self) -> None:
        self.service = AgentService(recover_persisted_jobs=False)
        self.request = FullAgentRunRequest(
            instruction="Open the requested record and verify its current state.",
            case_id="delivery-recovery-contract",
            auto_heal=True,
            generator_live_verify=False,
            closed_loop_required=False,
        )
        self.state = CaseState(
            case_id=self.request.case_id,
            requirement=self.request.instruction,
        )

    @staticmethod
    def _failure(failure_type: str, message: str) -> RunnerResult:
        return RunnerResult(
            success=False,
            summary=message,
            error=message,
            failure_diagnostics=[
                RunnerFailureDiagnostic(
                    failure_type=failure_type,
                    failure_stage="click",
                    message=message,
                )
            ],
        )

    @staticmethod
    def _triage(owner: str) -> FailureTriageResult:
        categories = {
            "planner": "planner_observation_gap",
            "generator": "generated_spec_invalid",
            "healer": "locator_gap",
            "stop": "environment_or_dependency",
        }
        return FailureTriageResult(
            category=categories[owner],
            summary=f"route to {owner}",
            recommended_owner=owner,
            healer_allowed=owner == "healer",
            should_rerun_planner=owner == "planner",
            should_rerun_generator=owner == "generator",
            is_environment_blocker=owner == "stop",
        )

    @staticmethod
    def _classify_outcome(*, runner: RunnerResult, **_: object) -> HealingOutcome:
        return HealingOutcome(
            status="PASSED" if runner.success else "INTERNAL_AUTOMATION_FAILURE",
            summary="candidate passed" if runner.success else "candidate budget stopped",
            testerVisible=False,
            internalOnly=not runner.success,
        )

    def _run(
        self,
        *,
        runners: list[RunnerResult],
        triages: list[FailureTriageResult],
        generators: list[GeneratedTestResult] | None = None,
        healers: list[HealerRunResult] | None = None,
        planners: list[PlannerRunResult] | None = None,
        case_states: list[CaseState] | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        generator_effect: object = generators if generators is not None else AssertionError(
            "Generator must not own this recovery"
        )
        healer_effect: object = healers if healers is not None else AssertionError(
            "Healer must not own this recovery"
        )
        planner_effect: object = planners if planners is not None else AssertionError(
            "Planner must not own this recovery"
        )
        healing_input = SimpleNamespace(failure=SimpleNamespace(fingerprint="failure-fingerprint"))
        state_effect = iter(case_states) if case_states is not None else (lambda *_args, **_kwargs: self.state)

        with (
            patch.object(self.service, "_ensure_case_state", return_value=self.state),
            patch.object(self.service, "get_case_state", side_effect=state_effect),
            patch.object(self.service, "_update_case", return_value=self.state),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "run_runner", side_effect=runners) as run_runner,
            patch.object(self.service, "run_generator", side_effect=generator_effect) as run_generator,
            patch.object(self.service, "run_healer", side_effect=healer_effect) as run_healer,
            patch.object(self.service, "run_planner", side_effect=planner_effect) as run_planner,
            patch("agent.service.triage_runner_failure", side_effect=triages) as triage,
            # Runtime orchestration fixtures intentionally use tiny TypeScript
            # snippets and an empty DSL. Static/Manifest gate behavior is
            # covered separately; these tests isolate proposal/Runner control
            # flow and therefore accept every otherwise-distinct fixture.
            patch("agent.service._recovery_candidate_gate_error", return_value=""),
            patch("agent.service.build_healing_input", return_value=healing_input),
            patch("agent.service.healing_input_dict", return_value={}),
            patch("agent.service.healing_attempt_evidence", return_value={}),
            patch("agent.service.classify_healing_outcome", side_effect=self._classify_outcome),
            patch("agent.service.load_job_state", return_value=None),
        ):
            result = self.service._run_full_agent_runner_with_heal(
                request=self.request,
                job_id="job-delivery-recovery-contract",
                case_id=self.request.case_id,
                instruction=self.request.instruction,
                generated_code=self.CANDIDATE_1,
                plan_markdown="# Approved plan",
                action_dsl=self.ACTION_DSL,
            )

        mocks: dict[str, object] = {
            "runner": run_runner,
            "triage": triage,
            "generator": run_generator,
            "healer": run_healer,
            "planner": run_planner,
        }
        return result, mocks

    def test_each_new_failure_is_retriaged_and_can_change_owner(self) -> None:
        first = self._failure("FIRST_FAILURE", "first Runner failure")
        second = self._failure("SECOND_FAILURE", "second Runner failure")
        passed = RunnerResult(success=True, summary="third candidate passed")

        result, mocks = self._run(
            runners=[first, second, passed],
            triages=[self._triage("generator"), self._triage("healer")],
            generators=[
                GeneratedTestResult(
                    success=True,
                    summary="generated candidate two",
                    code=self.CANDIDATE_2,
                    action_dsl=self.ACTION_DSL_2,
                )
            ],
            healers=[
                HealerRunResult(
                    success=True,
                    summary="healed candidate three",
                    healed_code=self.CANDIDATE_3,
                    healed_action_dsl=self.ACTION_DSL_3,
                    repair_layer="locator",
                )
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual(3, result["candidate_count"])
        self.assertEqual(3, mocks["runner"].call_count)
        self.assertEqual(2, mocks["triage"].call_count)
        self.assertIs(first, mocks["triage"].call_args_list[0].args[0])
        self.assertIs(second, mocks["triage"].call_args_list[1].args[0])
        self.assertEqual(1, mocks["generator"].call_count)
        self.assertEqual(1, mocks["healer"].call_count)
        self.assertEqual(0, mocks["planner"].call_count)
        self.assertFalse(mocks["generator"].call_args.args[0].verify_with_runner)
        self.assertIn("second Runner failure", mocks["healer"].call_args.args[0].failure_context)
        self.assertEqual(
            ["generator", "healer"],
            [
                item["recovery_owner"]
                for item in result["auto_recovery_attempts"]
                if item.get("recovery_owner")
            ],
        )

    def test_each_generator_proposal_receives_the_latest_runner_evidence(self) -> None:
        first = self._failure("FIRST_FAILURE", "first Runner evidence")
        second = self._failure("SECOND_FAILURE", "new second Runner evidence")
        passed = RunnerResult(success=True, summary="third candidate passed")

        result, mocks = self._run(
            runners=[first, second, passed],
            triages=[self._triage("generator"), self._triage("generator")],
            generators=[
                GeneratedTestResult(success=True, code=self.CANDIDATE_2, action_dsl=self.ACTION_DSL_2),
                GeneratedTestResult(success=True, code=self.CANDIDATE_3, action_dsl=self.ACTION_DSL_3),
            ],
        )

        self.assertTrue(result["success"])
        requests = [call.args[0] for call in mocks["generator"].call_args_list]
        self.assertEqual(2, len(requests))
        first_dossier = requests[0].recovery_dossier
        second_dossier = requests[1].recovery_dossier
        self.assertIsNotNone(first_dossier)
        self.assertIsNotNone(second_dossier)
        self.assertIn("first Runner evidence", first_dossier.latest_failure_summary)
        self.assertEqual("FIRST_FAILURE", first_dossier.latest_failure_type)
        self.assertEqual(self.CANDIDATE_1, first_dossier.previous_candidate_code)
        self.assertIn("new second Runner evidence", second_dossier.latest_failure_summary)
        self.assertEqual("SECOND_FAILURE", second_dossier.latest_failure_type)
        self.assertEqual(self.CANDIDATE_2, second_dossier.previous_candidate_code)
        self.assertNotEqual(
            first_dossier.latest_failure_fingerprint,
            second_dossier.latest_failure_fingerprint,
        )

    def test_configured_budget_can_run_more_than_three_distinct_candidates(self) -> None:
        self.request = self.request.model_copy(update={"auto_recovery_max_cycles": 5})
        failures = [
            self._failure("FIRST_FAILURE", "first Runner failure"),
            self._failure("SECOND_FAILURE", "second Runner failure"),
            self._failure("THIRD_FAILURE", "third Runner failure"),
            self._failure("FOURTH_FAILURE", "fourth Runner failure"),
            self._failure("FIFTH_FAILURE", "fifth Runner failure"),
        ]
        result, mocks = self._run(
            runners=failures,
            triages=[self._triage("generator") for _ in failures],
            generators=[
                GeneratedTestResult(success=True, code=self.CANDIDATE_2, action_dsl=self.ACTION_DSL_2),
                GeneratedTestResult(success=True, code=self.CANDIDATE_3, action_dsl=self.ACTION_DSL_3),
                GeneratedTestResult(success=True, code=self.CANDIDATE_4, action_dsl=self.ACTION_DSL_4),
                GeneratedTestResult(success=True, code=self.CANDIDATE_5, action_dsl=self.ACTION_DSL_5),
            ],
        )

        self.assertFalse(result["success"])
        self.assertEqual(5, result["candidate_count"])
        self.assertEqual(5, result["runner_candidate_count"])
        self.assertEqual(5, mocks["runner"].call_count)
        self.assertEqual(5, mocks["triage"].call_count)
        self.assertEqual(4, mocks["generator"].call_count)
        self.assertGreaterEqual(result["recovery_elapsed_seconds"], 0.0)
        self.assertIsInstance(result["proposal_attempts"], list)
        self.assertIsInstance(result["proposal_rejections"], list)
        self.assertIn("budget exhausted", result["auto_recovery_stop_reason"])

    def test_rejected_duplicate_proposal_consumes_no_runner_and_can_be_reproposed(self) -> None:
        failed = self._failure("SAME_FAILURE", "the latest Runner failure")
        passed = RunnerResult(success=True, summary="different proposal passed")
        result, mocks = self._run(
            runners=[failed, passed],
            triages=[self._triage("generator")],
            generators=[
                GeneratedTestResult(
                    success=True,
                    code=self.CANDIDATE_1,
                    action_dsl=self.ACTION_DSL,
                ),
                GeneratedTestResult(
                    success=True,
                    code=self.CANDIDATE_2,
                    action_dsl=self.ACTION_DSL_2,
                ),
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual(2, result["candidate_count"])
        self.assertEqual(2, result["runner_candidate_count"])
        self.assertEqual(2, mocks["runner"].call_count)
        self.assertEqual(1, mocks["triage"].call_count)
        self.assertEqual(2, mocks["generator"].call_count)
        self.assertGreaterEqual(len(result["proposal_attempts"]), 2)
        self.assertEqual(1, len(result["proposal_rejections"]))
        self.assertIn("duplicate", str(result["proposal_rejections"][0]).lower())
        self.assertEqual(self.CANDIDATE_2, result["final_generated_code"])

    def test_initial_gate_rejection_is_audited_and_first_strategy_is_not_skipped(self) -> None:
        passed = RunnerResult(success=True, summary="first recovery proposal passed")
        # Force the staged initial candidate into the same proposal-only path
        # used by Generator no-code/coverage failures.
        with (
            patch.object(self.service, "_ensure_case_state", return_value=self.state),
            patch.object(self.service, "get_case_state", return_value=self.state),
            patch.object(self.service, "_update_case", return_value=self.state),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "run_runner", return_value=passed) as runner,
            patch.object(
                self.service,
                "run_generator",
                return_value=GeneratedTestResult(
                    success=True,
                    code=self.CANDIDATE_2,
                    action_dsl=self.ACTION_DSL_2,
                ),
            ) as generator,
            patch("agent.service.classify_healing_outcome", side_effect=self._classify_outcome),
            patch("agent.service.load_job_state", return_value=None),
        ):
            result = self.service._run_full_agent_runner_with_heal(
                request=self.request,
                job_id="job-initial-gate-audit",
                case_id=self.request.case_id,
                instruction=self.request.instruction,
                generated_code=self.CANDIDATE_1,
                plan_markdown="# Approved plan",
                action_dsl=self.ACTION_DSL,
                initial_proposal_failure="BUSINESS_COVERAGE_GAP: missing required assertion",
                initial_failure_type="BUSINESS_COVERAGE_GAP",
            )

        self.assertTrue(result["success"])
        self.assertEqual(1, runner.call_count)
        self.assertEqual(1, generator.call_count)
        self.assertGreaterEqual(len(result["proposal_attempts"]), 2)
        self.assertFalse(result["proposal_attempts"][0]["accepted"])
        self.assertIn("repair_failed_dsl_action", result["proposal_attempts"][1]["strategy"])

    def test_same_failure_type_with_new_evidence_is_not_treated_as_mechanical_retry(self) -> None:
        passed = RunnerResult(success=True, summary="latest evidence produced a passing candidate")

        result, mocks = self._run(
            runners=[
                self._failure("SAME_FAILURE_TYPE", "target A was missing"),
                self._failure("SAME_FAILURE_TYPE", "target B was ambiguous"),
                passed,
            ],
            triages=[self._triage("generator"), self._triage("generator")],
            generators=[
                GeneratedTestResult(success=True, code=self.CANDIDATE_2, action_dsl=self.ACTION_DSL_2),
                GeneratedTestResult(success=True, code=self.CANDIDATE_3, action_dsl=self.ACTION_DSL_3),
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual(3, result["candidate_count"])
        self.assertEqual(3, mocks["runner"].call_count)

    def test_failure_fingerprint_includes_structured_live_evidence(self) -> None:
        common = {
            "success": False,
            "summary": "TimeoutError: locator.click timed out",
            "error": "TimeoutError: locator.click timed out",
        }
        first = RunnerResult(
            **common,
            failure_diagnostics=[
                RunnerFailureDiagnostic(
                    failure_type="LOCATOR_NOT_FOUND",
                    failure_stage="click",
                    message="No visible candidate matched the dynamic target.",
                    semantic_target={"role": "button", "name": "Open record"},
                    current_url="https://example.test/records",
                    visible_count=0,
                )
            ],
        )
        changed = RunnerResult(
            **common,
            failure_diagnostics=[
                RunnerFailureDiagnostic(
                    failure_type="LOCATOR_NOT_FOUND",
                    failure_stage="click",
                    message="Two visible candidates matched the dynamic target.",
                    semantic_target={"role": "link", "name": "Open record"},
                    current_url="https://example.test/search",
                    visible_count=2,
                )
            ],
        )

        self.assertNotEqual(
            _recovery_failure_fingerprint(first),
            _recovery_failure_fingerprint(changed),
        )

    def test_auto_heal_false_stops_when_triage_selects_healer(self) -> None:
        self.request = self.request.model_copy(update={"auto_heal": False})
        result, mocks = self._run(
            runners=[self._failure("LOCATOR_NOT_FOUND", "the target was not found")],
            triages=[self._triage("healer")],
        )

        self.assertFalse(result["success"])
        self.assertEqual(1, result["candidate_count"])
        self.assertEqual(1, mocks["runner"].call_count)
        self.assertEqual(0, mocks["healer"].call_count)
        self.assertIn("automatic healing is disabled", result["auto_recovery_stop_reason"])

    def test_explicit_environment_blocker_stops_without_another_proposal(self) -> None:
        result, mocks = self._run(
            runners=[self._failure("ENVIRONMENT_BLOCKED", "the required account is unavailable")],
            triages=[self._triage("stop")],
        )

        self.assertFalse(result["success"])
        self.assertEqual(1, mocks["runner"].call_count)
        self.assertEqual(1, mocks["triage"].call_count)
        self.assertEqual(0, mocks["planner"].call_count)
        self.assertEqual(0, mocks["generator"].call_count)
        self.assertEqual(0, mocks["healer"].call_count)
        self.assertIn("route to stop", result["auto_recovery_stop_reason"])

    def test_unknown_internal_failure_gets_a_diagnostic_recovery_attempt(self) -> None:
        unknown = FailureTriageResult(
            category="unknown",
            summary="diagnose the unknown internal failure",
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
        )
        result, mocks = self._run(
            runners=[
                self._failure("UNKNOWN", "an unclassified internal execution failure"),
                RunnerResult(success=True, summary="diagnostic repair passed"),
            ],
            triages=[unknown],
            healers=[
                HealerRunResult(
                    success=True,
                    healed_code=self.CANDIDATE_2,
                    healed_action_dsl=self.ACTION_DSL_2,
                    repair_layer="diagnostic",
                )
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual("single_diagnostic_heal", self.request.unknown_failure_policy)
        self.assertEqual(1, mocks["healer"].call_count)
        self.assertEqual(2, mocks["runner"].call_count)

    def test_only_a_runner_pass_marks_the_final_typescript_verified(self) -> None:
        self.request = self.request.model_copy(update={"auto_recovery_max_cycles": 1})
        failed_result, _ = self._run(
            runners=[self._failure("SPEC_FAILURE", "candidate failed Runner")],
            triages=[self._triage("generator")],
        )
        self.assertFalse(failed_result["success"])
        self.assertFalse(failed_result["final_code_verified"])

        passed_result, mocks = self._run(
            runners=[RunnerResult(success=True, summary="candidate passed Runner")],
            triages=[],
        )
        self.assertTrue(passed_result["success"])
        self.assertTrue(passed_result["final_code_verified"])
        self.assertEqual(1, mocks["runner"].call_count)

    def test_configured_candidate_budget_can_reduce_total_candidates(self) -> None:
        self.request = self.request.model_copy(update={"auto_recovery_max_cycles": 1})
        result, mocks = self._run(
            runners=[self._failure("SPEC_FAILURE", "candidate one failed")],
            triages=[self._triage("generator")],
        )

        self.assertFalse(result["success"])
        self.assertEqual(1, result["candidate_count"])
        self.assertEqual(1, mocks["runner"].call_count)
        self.assertEqual(0, mocks["generator"].call_count)
        self.assertIn("budget exhausted", result["auto_recovery_stop_reason"])

    def test_runner_normalized_executable_is_registered_against_duplicate_recovery(self) -> None:
        submitted = self.CANDIDATE_1
        normalized = self.CANDIDATE_2
        executed_state = self.state.model_copy(
            update={
                "generated_code": normalized,
                "generated_code_origin": "action_dsl",
                "action_dsl": self.ACTION_DSL,
                "plan_markdown": "# Approved plan",
            }
        )
        distinct_state = executed_state.model_copy(
            update={
                "generated_code": self.CANDIDATE_3,
                "generated_code_origin": "generator",
            }
        )
        result, mocks = self._run(
            runners=[
                self._failure("SPEC_FAILURE", "normalized candidate failed"),
                RunnerResult(success=True, summary="distinct reproposal passed"),
            ],
            triages=[self._triage("generator")],
            generators=[
                GeneratedTestResult(
                    success=True,
                    code=normalized,
                    action_dsl=self.ACTION_DSL,
                ),
                GeneratedTestResult(
                    success=True,
                    code=self.CANDIDATE_3,
                    action_dsl=self.ACTION_DSL_3,
                ),
            ],
            case_states=[self.state, executed_state, distinct_state, distinct_state],
        )

        self.assertNotEqual(_recovery_code_fingerprint(submitted), _recovery_code_fingerprint(normalized))
        self.assertTrue(result["success"])
        self.assertEqual(2, mocks["runner"].call_count)
        self.assertEqual(2, mocks["generator"].call_count)
        self.assertEqual(2, result["candidate_count"])
        self.assertEqual(self.CANDIDATE_3, result["final_generated_code"])
        self.assertEqual(1, len(result["proposal_rejections"]))

    def test_planner_is_the_only_owner_and_generator_only_compiles_its_plan(self) -> None:
        failed = self._failure("STALE_OBSERVATION", "the observed page state is stale")
        passed = RunnerResult(success=True, summary="refreshed candidate passed")
        self.request = self.request.model_copy(
            update={
                "generation_context": PlatformGenerationContext(
                    target_platform_case_id="platform-case-17",
                    target_case_in_graph=True,
                    project_case_graph_updated_at="2026-08-12T00:00:00Z",
                )
            }
        )
        result, mocks = self._run(
            runners=[failed, passed],
            triages=[self._triage("planner")],
            planners=[
                PlannerRunResult(
                    success=True,
                    plan_markdown="# Refreshed observed plan",
                    planner_live_observed=True,
                )
            ],
            generators=[
                GeneratedTestResult(
                    success=True,
                    code=self.CANDIDATE_2,
                    action_dsl=self.ACTION_DSL_2,
                )
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual(2, result["candidate_count"])
        self.assertEqual(1, mocks["planner"].call_count)
        self.assertEqual(1, mocks["generator"].call_count)
        self.assertEqual(0, mocks["healer"].call_count)
        planner_request = mocks["planner"].call_args.args[0]
        self.assertEqual(self.request.generation_context, planner_request.generation_context)
        generator_request = mocks["generator"].call_args.args[0]
        self.assertIn("Refreshed observed plan", generator_request.approved_plan)
        self.assertFalse(generator_request.verify_with_runner)
        self.assertEqual("planner", result["auto_recovery_attempts"][0]["recovery_owner"])

    def test_healer_repair_history_records_each_candidate_runner_result(self) -> None:
        first = self._failure("LOCATOR_NOT_FOUND", "first locator failure")
        second = self._failure("LOCATOR_NOT_FOUND", "second locator failure")
        passed = RunnerResult(success=True, summary="second healer strategy passed")
        result, mocks = self._run(
            runners=[first, second, passed],
            triages=[self._triage("healer"), self._triage("healer")],
            healers=[
                HealerRunResult(
                    success=True,
                    healed_code=self.CANDIDATE_2,
                    healed_action_dsl=self.ACTION_DSL_2,
                    repair_layer="locator",
                ),
                HealerRunResult(
                    success=True,
                    healed_code=self.CANDIDATE_3,
                    healed_action_dsl=self.ACTION_DSL_3,
                    repair_layer="interaction",
                ),
            ],
        )

        self.assertTrue(result["success"])
        self.assertEqual(3, mocks["runner"].call_count)
        self.assertEqual(2, mocks["healer"].call_count)
        second_request_history = mocks["healer"].call_args_list[1].args[0].repair_history
        self.assertEqual(1, len(second_request_history))
        self.assertFalse(
            second_request_history[0]["runnerSuccess"],
            "The next Healer must know that its predecessor was actually run and failed",
        )
        self.assertTrue(second_request_history[0]["resultFingerprint"])

        history = result["repair_history"]
        self.assertEqual(2, len(history))
        self.assertTrue(
            all(item["runnerSuccess"] is not None for item in history),
            "Repair history must contain only candidates that actually reached Local Runner",
        )
        self.assertFalse(history[0]["runnerSuccess"])
        self.assertTrue(history[1]["runnerSuccess"])


if __name__ == "__main__":
    unittest.main()
