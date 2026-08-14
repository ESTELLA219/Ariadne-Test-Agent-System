from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import case_drafts, cases, route_assets, run_artifacts, service as service_module, service_store
from agent.action_schema import parse_action_plan_json
from agent.route_assets import RouteNodeAsset
from agent.schemas import GeneratedTestResult, HealerRunResult, PlannerRunResult, RouteCheckpoint, RouteFragment, RunnerFailureDiagnostic, RunnerResult, TestArchitectResult, TestCaseDraft, TestCaseDraftStep, TestSuiteDraft
from agent.service import (
    AgentService,
    _action_dsl_requires_login,
    _action_dsl_report_steps,
    _compose_action_dsl_sequence,
    _instruction_action_contract_gaps,
    _platform_case_goal_text,
    _platform_structured_steps_need_refresh,
    _single_case_action_contract_gaps,
    _platform_case_recovery_audit,
    _runtime_login_recovery_setup_action_dsl,
    _instruction_requires_suite_contract,
    _suite_pipeline_contract_gaps,
)
from agent.service_schemas import (
    FullAgentContinueRequest,
    FullAgentRunRequest,
    JobState,
    PlatformDirectParentCaseVersion,
    PlatformGenerationContext,
    PlannerRequest,
    RouteAssetArtifactsRequest,
    RunnerRequest,
    SaveGeneratedCodeRequest,
    SuiteItemPatchRequest,
    SuiteRunRequest,
    SuiteUpdateRequest,
)
from agent.service_store import save_job_state


def _dsl(*texts: str) -> str:
    return json.dumps(
        {
            "steps": [{"action": "click_text", "text": text} for text in texts],
            "notes": [],
        },
        ensure_ascii=False,
    )


def _executable_mock_code(test_name: str, *required_values: str) -> str:
    """Return a complete candidate matching the Runner/Healer source contract."""

    test_name_literal = "'" + test_name.replace("'", "\\'") + "'"
    return (
        "import { test } from '@playwright/test';\n"
        "import { expectPageOrPanelContains } from '../helpers';\n"
        f"test({test_name_literal}, async ({{ page }}) => {{\n"
        "  await expectPageOrPanelContains(page, "
        f"{json.dumps(list(required_values), ensure_ascii=False)});\n"
        "});"
    )


def _expect_dsl(*texts: str) -> str:
    return json.dumps(
        {
            "steps": [{"action": "expect_text_visible", "text": text} for text in texts],
            "notes": [],
        },
        ensure_ascii=False,
    )


def _phone_sms_login_dsl() -> str:
    return json.dumps(
        {
            "steps": [
                {"action": "click_text", "text": "手机号登录"},
                {"action": "fill_field", "label": "请输入手机号", "value": "13800000000"},
                {"action": "click_text", "text": "发送验证码"},
                {"action": "fill_field", "label": "请输入验证码", "value": "123456"},
                {"action": "click_text", "text": "政务门户"},
            ],
            "notes": [],
        },
        ensure_ascii=False,
    )


def _username_password_login_dsl() -> str:
    return json.dumps(
        {
            "steps": [
                {
                    "action": "login_with_fields",
                    "usernameEnv": "TEST_USERNAME",
                    "passwordEnv": "TEST_PASSWORD",
                    "captchaEnv": "TEST_CAPTCHA",
                },
                {"action": "click_text", "text": "Government Portal"},
            ],
            "notes": [],
        },
        ensure_ascii=False,
    )


class ServiceRouteAssetsTest(unittest.TestCase):
    def test_setup_recovery_keeps_runtime_login_prefix_and_drops_stale_navigation(self) -> None:
        original = json.dumps(
            {
                "steps": [
                    {"action": "expect_page_interactive"},
                    {
                        "action": "login_with_fields",
                        "usernameEnv": "TEST_USERNAME",
                        "passwordEnv": "TEST_PASSWORD",
                        "captchaEnv": "TEST_CAPTCHA",
                    },
                    {"action": "click_text", "text": "旧门户入口"},
                    {"action": "expect_text_visible", "text": "旧工作台"},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        )

        recovered = parse_action_plan_json(
            _runtime_login_recovery_setup_action_dsl(original)
        )

        self.assertEqual(
            ["expect_page_interactive", "login_with_fields"],
            [step.action for step in recovered.steps],
        )
        self.assertNotIn("旧门户入口", recovered.model_dump_json())

    def test_platform_case_recovery_audit_survives_transient_artifact_cleanup(self) -> None:
        audit = _platform_case_recovery_audit(
            {
                "items": [
                    {
                        "final_success": False,
                        "healing_started": True,
                        "healer_attempted": True,
                        "healer_success": False,
                        "healer_skip_reason": "Healer repair did not pass Runner.",
                        "generator_retry_attempted": True,
                        "auto_recovery_stop_reason": "Same failure after repair.",
                        "repair_history": [{"attempt": 1}],
                    }
                ]
            }
        )

        self.assertTrue(audit["healing_started"])
        self.assertTrue(audit["healer_attempted"])
        self.assertFalse(audit["healer_success"])
        self.assertEqual(audit["repair_attempt_count"], 1)
        self.assertIn("Same failure", audit["auto_recovery_stop_reason"])
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.original_assets_dir = route_assets.ROUTE_ASSETS_DIR
        self.original_case_drafts_dir = case_drafts.CASE_DRAFTS_DIR
        self.original_agent_state_dir = service_store.AGENT_STATE_DIR
        self.original_case_state_dir = service_store.CASE_STATE_DIR
        self.original_job_state_dir = service_store.JOB_STATE_DIR
        self.original_runs_dir = run_artifacts.RUNS_DIR
        self.original_service_runs_dir = service_module.RUNS_DIR
        self.original_cases_dir = cases.CASES_DIR
        route_assets.ROUTE_ASSETS_DIR = root / "route_assets"
        case_drafts.CASE_DRAFTS_DIR = root / "case_drafts"
        service_store.AGENT_STATE_DIR = root / "agent_state"
        service_store.CASE_STATE_DIR = service_store.AGENT_STATE_DIR / "cases"
        service_store.JOB_STATE_DIR = service_store.AGENT_STATE_DIR / "jobs"
        run_artifacts.RUNS_DIR = root / "runs"
        service_module.RUNS_DIR = run_artifacts.RUNS_DIR
        cases.CASES_DIR = root / "cases"

    def tearDown(self) -> None:
        route_assets.ROUTE_ASSETS_DIR = self.original_assets_dir
        case_drafts.CASE_DRAFTS_DIR = self.original_case_drafts_dir
        service_store.AGENT_STATE_DIR = self.original_agent_state_dir
        service_store.CASE_STATE_DIR = self.original_case_state_dir
        service_store.JOB_STATE_DIR = self.original_job_state_dir
        run_artifacts.RUNS_DIR = self.original_runs_dir
        service_module.RUNS_DIR = self.original_service_runs_dir
        cases.CASES_DIR = self.original_cases_dir
        self.tempdir.cleanup()

    def test_full_auto_default_item_limit_covers_complete_architect_suite(self) -> None:
        request = FullAgentRunRequest(
            instruction="Run the complete suite.",
            initial_url="https://example.test",
        )

        self.assertEqual(30, request.max_auto_items)
        self.assertFalse(request.require_architect_approval)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_pipeline_prefix_skip_drops_stale_checkpoint_and_duplicate_tail(self) -> None:
        existing_pipeline = _dsl("login", "search village", "open village app")
        stale_parent_checkpoint = _expect_dsl("portal workbench", "product entry")
        duplicate_tail = _dsl("search village", "open village app")

        composed = _compose_action_dsl_sequence(
            [
                ("existing_pipeline", existing_pipeline),
                ("portal_route_asset", stale_parent_checkpoint),
                ("current_tail", duplicate_tail),
            ],
            divergent_prefix_policy="skip",
        )
        plan = parse_action_plan_json(composed)

        self.assertEqual(
            [
                ("click_text", "login"),
                ("click_text", "search village"),
                ("click_text", "open village app"),
            ],
            [(step.action, getattr(step, "text", "")) for step in plan.steps],
        )
        self.assertNotIn("portal workbench", [getattr(step, "text", "") for step in plan.steps])

    def test_pipeline_append_policy_keeps_assertion_only_generated_tail(self) -> None:
        composed = _compose_action_dsl_sequence(
            [
                ("existing_pipeline", _dsl("login", "open village app")),
                ("current_tail", _expect_dsl("business dashboard")),
            ]
        )
        plan = parse_action_plan_json(composed)

        self.assertEqual(
            [
                ("click_text", "login"),
                ("click_text", "open village app"),
                ("expect_text_visible", "business dashboard"),
            ],
            [(step.action, getattr(step, "text", "")) for step in plan.steps],
        )

    def test_suite_pipeline_contract_detects_omitted_state_producing_items(self) -> None:
        suite = TestSuiteDraft(
            suite_id="suite_contract_gate",
            source_requirement="Open the portal, buy, refund, and inspect the same order.",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="open_portal",
                    title="Open portal",
                    instruction='Click "Portal".',
                    checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                )
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="buy_ticket",
                    title="Buy ticket",
                    instruction='Click "Buy".',
                    success_criteria=['The page shows "Purchased".'],
                ),
                TestCaseDraft(
                    draft_id="refund_ticket",
                    title="Refund ticket",
                    instruction='Click "Refund" for the purchased ticket.',
                    depends_on_drafts=["buy_ticket"],
                    success_criteria=['The page shows "Refunded".'],
                ),
                TestCaseDraft(
                    draft_id="inspect_refund",
                    title="Inspect refund",
                    instruction='Click "Details" and verify "Refunded".',
                    depends_on_drafts=["refund_ticket"],
                    success_criteria=['The details show "Refunded".'],
                ),
            ],
        )
        runnable_items = [
            {"kind": "route", "item_id": "open_portal"},
            {"kind": "draft", "item_id": "buy_ticket"},
            {"kind": "draft", "item_id": "refund_ticket"},
            {"kind": "draft", "item_id": "inspect_refund"},
        ]

        gaps = _suite_pipeline_contract_gaps(
            suite,
            runnable_items,
            _dsl("Portal", "Details", "Refunded"),
        )

        self.assertEqual(["buy_ticket", "refund_ticket"], [gap["item_id"] for gap in gaps])
        self.assertEqual(
            [],
            _suite_pipeline_contract_gaps(
                suite,
                runnable_items,
                _dsl("Portal", "Buy", "Purchased", "Refund", "Refunded", "Details"),
            ),
        )

    def test_get_job_status_reaudits_legacy_incomplete_suite_pass(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_legacy_false_pass",
                source_requirement="Buy and refund the same ticket.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction='Click "Portal".',
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                    )
                ],
                drafts=[
                    TestCaseDraft(
                        draft_id="buy_ticket",
                        title="Buy ticket",
                        instruction='Click "Buy".',
                        success_criteria=['The page shows "Purchased".'],
                    ),
                    TestCaseDraft(
                        draft_id="refund_ticket",
                        title="Refund ticket",
                        instruction='Click "Refund".',
                        depends_on_drafts=["buy_ticket"],
                        success_criteria=['The page shows "Refunded".'],
                    ),
                ],
            )
        )
        stored_result = {
            "success": True,
            "execution_mode": "suite_pipeline",
            "suite_id": suite.suite_id,
            "pipeline_runner_success": True,
            "pipeline_code_verified": True,
            "pipeline_action_dsl": _dsl("Portal", "Refunded"),
            "items": [
                {"kind": "route", "item_id": "open_portal", "instruction": 'Click "Portal".'},
                {"kind": "draft", "item_id": "buy_ticket", "instruction": 'Click "Buy".'},
                {"kind": "draft", "item_id": "refund_ticket", "instruction": 'Click "Refund".'},
            ],
        }
        save_job_state(
            JobState(
                job_id="job_legacy_false_pass",
                kind="full_agent",
                status="completed",
                suite_id=suite.suite_id,
                result=stored_result,
            )
        )

        status = AgentService(max_workers=1).get_job_status(
            "job_legacy_false_pass",
            include_large_artifacts=True,
        )

        self.assertFalse(status.result["success"])
        self.assertTrue(status.result["pipeline_runner_success"])
        self.assertFalse(status.result["pipeline_code_verified"])
        self.assertTrue(status.result["historical_contract_reaudit"])
        self.assertEqual(["buy_ticket", "refund_ticket"], [gap["item_id"] for gap in status.result["pipeline_contract_gaps"]])

        persisted = service_store.load_job_state("job_legacy_false_pass")
        self.assertTrue(persisted.result["success"])
        self.assertNotIn("historical_contract_reaudit", persisted.result)

    def test_stateful_multi_stage_requirement_requires_suite_contract(self) -> None:
        instruction = (
            "Open the portal -> search the ticket system -> buy a ticket -> open orders -> "
            "refund the newly purchased ticket -> inspect its refunded status. "
            "The record used by every later assertion must be created by this same run."
        )

        self.assertTrue(_instruction_requires_suite_contract(instruction))
        self.assertFalse(_instruction_requires_suite_contract("Open the portal dashboard."))

    def test_direct_route_contract_rejects_missing_explicit_business_actions(self) -> None:
        instruction = 'Click "Portal", then "Buy", then "Refund", and verify "Refunded".'

        self.assertEqual(
            ["Buy", "Refund"],
            _instruction_action_contract_gaps(instruction, _dsl("Portal", "Refunded")),
        )
        self.assertEqual(
            [],
            _instruction_action_contract_gaps(instruction, _dsl("Portal", "Buy", "Refund", "Refunded")),
        )

    def test_single_case_contract_ignores_precondition_and_rejects_partial_refund_dsl(self) -> None:
        instruction = (
            "## 用例信息\n"
            "编号：TC-0004\n"
            "名称：购票退票测试\n"
            "描述：点击“门票”后点击“出票并打印”，再进入“订单”下的“统一订单”，"
            "找到刚购入的票后点击“退票”，点击“提交退票”，最后在“详情”中验证“已退款”。\n"
            "## 前置条件\n"
            "来源用例：TC-0006；点击序号为“6”的条目右侧“详情”。\n"
        )
        self.assertIn("出票并打印", _platform_case_goal_text(instruction))
        self.assertNotIn("序号为“6”", _platform_case_goal_text(instruction))

        partial = json.dumps(
            {
                "steps": [
                    {"action": "click_menu_item", "text": "门票"},
                    {"action": "click_menu_item", "text": "出票并打印"},
                ],
                "notes": ["TEST_DATA_REQUIRED"],
            },
            ensure_ascii=False,
        )
        gaps = _single_case_action_contract_gaps(instruction, partial)
        self.assertIn("订单", gaps)
        self.assertIn("统一订单", gaps)
        self.assertIn("退票", gaps)
        self.assertIn("提交退票", gaps)
        self.assertIn("已退款", gaps)
        self.assertIn("本次业务对象捕获证据（capture_order_number）", gaps)

    def test_action_dsl_report_steps_preserve_helper_actions_for_platform_delivery(self) -> None:
        action_dsl = json.dumps(
            {
                "steps": [
                    {"action": "click_menu_item", "text": "订单"},
                    {"action": "capture_order_number", "label": "订单号", "contextKey": "createdOrderNumber", "sourceType": "network-response", "sourceRef": "POST /orders", "evidenceRef": "response.orderNo"},
                    {"action": "expect_page_or_panel_contains", "texts": ["已退款"]},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        )
        steps = _action_dsl_report_steps(action_dsl)
        self.assertEqual("打开初始页面", steps[0]["action"])
        self.assertIn("订单", steps[1]["action"])
        self.assertIn("createdOrderNumber", steps[2]["action"])
        self.assertIn("已退款", steps[3]["action"])

    def test_platform_step_refresh_only_replaces_generic_seed_steps(self) -> None:
        self.assertTrue(
            _platform_structured_steps_need_refresh(
                [
                    {
                        "action": "打开页面 {{baseUrl}}",
                        "expectedResult": "任意通用预期",
                    }
                ]
            )
        )
        self.assertFalse(
            _platform_structured_steps_need_refresh(
                [
                    {
                        "action": "点击“退票”",
                        "expectedResult": "退票弹窗应打开",
                    }
                ]
            )
        )

    def test_full_auto_reuses_exact_saved_suite_when_architect_is_temporarily_unavailable(self) -> None:
        instruction = (
            "Open the portal -> search the ticket system -> buy a ticket -> open orders -> "
            "refund the newly purchased ticket -> inspect its refunded status. "
            "The record used by every later assertion must be created by this same run."
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                source_requirement=instruction,
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="complete_flow",
                        title="Complete flow",
                        instruction=instruction,
                        checkpoint=RouteCheckpoint(visible_texts=["Refunded"]),
                    )
                ],
            )
        )
        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_saved_suite_recovery", kind="full_agent"))
        expected = {
            "case_id": "case_saved_suite_recovery",
            "suite_id": suite.suite_id,
            "success": True,
            "items": [],
        }

        with (
            patch.object(
                service,
                "run_architect",
                return_value=TestArchitectResult(success=False, error="Could not connect", suite=None),
            ),
            patch.object(service, "_run_full_agent_approved_suite", return_value=expected) as approved_suite,
        ):
            result = service._run_full_agent_job(
                FullAgentRunRequest(
                    case_id="case_saved_suite_recovery",
                    instruction=instruction,
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_saved_suite_recovery",
            )

        self.assertEqual(expected, result)
        self.assertEqual(suite.suite_id, approved_suite.call_args.kwargs["suite"].suite_id)
        job = service.get_job_status("job_saved_suite_recovery", include_large_artifacts=True)
        self.assertTrue(job.artifact_refs["architect_suite_reused"])

    def test_full_auto_rejects_complex_single_case_fallback_without_suite_contract(self) -> None:
        instruction = (
            "Open the portal -> search the ticket system -> buy a ticket -> open orders -> "
            "refund the newly purchased ticket -> inspect its refunded status. "
            "The record used by every later assertion must be created by this same run."
        )
        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_missing_suite_contract", kind="full_agent"))

        with (
            patch.object(
                service,
                "run_architect",
                return_value=TestArchitectResult(success=False, error="Could not connect", suite=None),
            ),
            patch.object(
                service,
                "_run_full_agent_item",
                side_effect=AssertionError("Complex workflow must not degrade to a single case."),
            ),
        ):
            result = service._run_full_agent_job(
                FullAgentRunRequest(
                    case_id="case_missing_suite_contract",
                    instruction=instruction,
                    initial_url="https://different.example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_missing_suite_contract",
            )

        self.assertFalse(result["success"])
        self.assertEqual("Architect", result["failed_stage"])
        self.assertEqual("suite_contract_required", result["execution_mode"])

    def test_suite_pipeline_recovers_before_runner_when_reexplore_drops_buy_and_refund(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_contract_auto_recovery",
                source_requirement="Open the portal, buy a ticket, refund it, then inspect the refunded order.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        execution_order=1,
                        title="Open portal",
                        instruction='Click "Portal".',
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                    )
                ],
                drafts=[
                    TestCaseDraft(
                        draft_id="buy_ticket",
                        execution_order=2,
                        title="Buy ticket",
                        instruction='Click "Buy".',
                        success_criteria=['The page shows "Purchased".'],
                    ),
                    TestCaseDraft(
                        draft_id="refund_ticket",
                        execution_order=3,
                        title="Refund ticket",
                        instruction='Click "Refund" for the purchased ticket.',
                        depends_on_drafts=["buy_ticket"],
                        success_criteria=['The page shows "Refunded".'],
                    ),
                    TestCaseDraft(
                        draft_id="inspect_refund",
                        execution_order=4,
                        title="Inspect refund",
                        instruction='Click "Details" and verify "Refunded".',
                        depends_on_drafts=["refund_ticket"],
                        success_criteria=['The details show "Refunded".'],
                    ),
                ],
            )
        )
        generated_dsls = [
            _dsl("Portal"),
            _dsl("Portal", "Buy", "Purchased"),
            _dsl("Portal", "Buy", "Purchased", "Refund", "Refunded"),
            _dsl("Portal", "Details", "Refunded"),
            _dsl("Portal", "Buy", "Purchased", "Refund", "Refunded", "Details"),
        ]
        captured: dict[str, object] = {"planner": 0, "generator": 0, "runner": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner"] = int(captured["planner"]) + 1
            return PlannerRunResult(
                success=True,
                plan_markdown="# Complete plan\n\n- Execute the requested flow.",
                setup_reexplore_used=bool(kwargs.get("setup_action_dsl")),
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator"] = int(captured["generator"]) + 1
            index = int(captured["generator"]) - 1
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('candidate', async () => {});",
                action_dsl=generated_dsls[index],
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] = int(captured["runner"]) + 1
            captured["runner_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_contract_auto_recovery", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url=suite.initial_url,
                    suite_pipeline_mode=True,
                    auto_heal=True,
                    auto_recovery_max_cycles=2,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_contract_auto_recovery",
                suite=suite,
                requested_case_id="case_contract_auto_recovery",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual(5, captured["planner"])
        self.assertEqual(5, captured["generator"])
        self.assertEqual(1, captured["runner"])
        self.assertEqual([], result["pipeline_contract_gaps"])
        self.assertEqual(1, len(result["pipeline_contract_recovery_attempts"]))
        runner_code = str(captured["runner_code"])
        for marker in ("Portal", "Buy", "Purchased", "Refund", "Refunded", "Details"):
            self.assertIn(marker, runner_code)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_code_only_healer_route_is_not_promoted_as_replayable_dsl_asset(self) -> None:
        route = RouteFragment(
            route_id="healed_route",
            title="Healed route",
            instruction="Open the healed route.",
            status="runner_passed",
            action_dsl=_dsl("Stale Target"),
            generated_code="import { test } from '@playwright/test';\ntest('healed', async () => {});",
            generated_code_origin="healer",
        )
        suite = TestSuiteDraft(
            suite_id="suite_healed_route",
            source_requirement="Open the healed route.",
            initial_url="https://example.test",
            route_fragments=[route],
        )

        self.assertIsNone(route_assets.promote_route_fragment_to_asset(suite, route))

        canonical_route = route.model_copy(update={"generated_code_origin": "action_dsl"})
        canonical_suite = suite.model_copy(update={"route_fragments": [canonical_route]})
        promoted = route_assets.promote_route_fragment_to_asset(canonical_suite, canonical_route)
        self.assertIsNotNone(promoted)
        assert promoted is not None
        self.assertEqual("action_dsl", promoted.generated_code_origin)

    def test_full_agent_runnable_items_skip_route_covered_drafts(self) -> None:
        suite = TestSuiteDraft(
            suite_id="suite_skip_route_covered",
            source_requirement="Open portal and run business case.",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="open_portal",
                    title="Open portal",
                    instruction="Open the portal workbench.",
                    end="Portal workbench",
                    checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                )
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="draft_covered",
                    title="Portal Smoke check",
                    instruction="Verify the portal workbench is visible.",
                    status="route_covered",
                    covered_by_route="open_portal",
                ),
                TestCaseDraft(
                    draft_id="draft_business",
                    title="Business case",
                    instruction="Verify the business page after the portal is open.",
                    depends_on_route="open_portal",
                ),
            ],
        )

        service = AgentService(max_workers=1)
        items = service._full_agent_runnable_items(
            suite,
            request=FullAgentRunRequest(
                instruction=suite.source_requirement,
                initial_url=suite.initial_url,
                max_auto_items=10,
            ),
        )

        self.assertEqual(["open_portal", "draft_business"], [item["item_id"] for item in items])

    def test_full_agent_runnable_items_respect_manual_execution_order_across_routes_and_drafts(self) -> None:
        suite = TestSuiteDraft(
            suite_id="suite_manual_order",
            source_requirement="Ticket lifecycle.",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="ticketing",
                    execution_order=1,
                    title="Open ticketing",
                    instruction="Open onsite ticketing.",
                ),
                RouteFragment(
                    route_id="orders",
                    execution_order=3,
                    title="Open orders",
                    instruction="Open unified orders.",
                ),
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="purchase",
                    execution_order=2,
                    title="Purchase ticket",
                    instruction="Purchase and issue a ticket.",
                    success_criteria=["Ticket is purchased."],
                ),
                TestCaseDraft(
                    draft_id="refund",
                    execution_order=4,
                    title="Refund ticket",
                    instruction="Refund the purchased ticket.",
                    success_criteria=["Ticket is refunded."],
                ),
            ],
        )

        items = AgentService(max_workers=1)._full_agent_runnable_items(
            suite,
            request=FullAgentRunRequest(
                instruction=suite.source_requirement,
                initial_url=suite.initial_url,
                max_permission_mode=True,
            ),
        )

        self.assertEqual(
            [("route", "ticketing"), ("draft", "purchase"), ("route", "orders"), ("draft", "refund")],
            [(item["kind"], item["item_id"]) for item in items],
        )

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_provided_route_asset_flow_rejects_different_target_url(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Mobile SMS login and open portal",
                instruction="Use mobile SMS login and open the government portal.",
                initial_url="https://platform-a.example.test/app/#/home",
                end="Government portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Government portal", "Workbench"]),
                action_dsl=_phone_sms_login_dsl(),
            )
        )

        service = AgentService(max_workers=1)
        flow = service._select_route_asset_flow(
            instruction="Use mobile SMS login and open the government portal.",
            initial_url="https://platform-b.example.test/app/#/home",
            auth_instruction="Use mobile SMS login and open the government portal.",
            route_asset_ids=[asset.asset_id],
            direct_for_provided_assets=True,
        )

        self.assertEqual({}, flow)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_resolves_route_asset_artifacts_and_persists_case_state(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )

        service = AgentService(max_workers=1)
        response = service.resolve_route_asset_artifacts(
            RouteAssetArtifactsRequest(
                case_id="case_route_assets",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                route_asset_ids=[asset.asset_id],
            )
        )

        self.assertEqual("explicit_assets", response.source)
        self.assertEqual([asset.asset_id], response.route_asset_ids)
        self.assertTrue(response.has_plan)
        self.assertTrue(response.has_action_dsl)
        self.assertTrue(response.has_generated_code)
        self.assertTrue(response.can_run_runner)

        state = service.get_case_state("case_route_assets")
        self.assertEqual([asset.asset_id], state.route_asset_ids)
        self.assertIn("Open Portal", state.action_dsl)
        self.assertTrue(state.plan_markdown.strip())
        self.assertTrue(state.generated_code.strip())

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_planner_resolves_suite_item_assets_as_setup_dsl(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id=case_drafts.suite_id_for("https://example.test", "Verify terminal business page."),
                source_requirement="Verify terminal business page.",
                initial_url="https://example.test",
                drafts=[
                    TestCaseDraft(
                        draft_id="draft_terminal",
                        title="Terminal business page",
                        instruction="Verify the terminal page after the portal is open.",
                        depends_on_assets=[asset.asset_id],
                        success_criteria=["The terminal page is visible."],
                    )
                ],
            )
        )

        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured.update(kwargs)
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Verify terminal page.")

        service = AgentService(max_workers=1)
        with patch("agent.service.run_planner_agent", side_effect=fake_planner_agent):
            result = service.run_planner(
                PlannerRequest(
                    case_id="case_planner_assets",
                    suite_id=suite.suite_id,
                    suite_item_id="draft_terminal",
                    instruction="Verify the terminal page after the portal is open.",
                    initial_url="https://example.test",
                    explorer_enabled=True,
                )
            )

        self.assertTrue(result.success)
        self.assertIn("Open Portal", str(captured.get("setup_action_dsl", "")))
        self.assertIn(asset.asset_id, str(captured.get("prepared_case_context", "")))
        state = service.get_case_state("case_planner_assets")
        self.assertEqual([asset.asset_id], state.route_asset_ids)
        self.assertTrue(state.plan_markdown.strip())
        self.assertIn("Open Portal", state.generated_code)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_runner_renders_route_asset_code_from_case_state(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        service = AgentService(max_workers=1)
        service.resolve_route_asset_artifacts(
            RouteAssetArtifactsRequest(
                case_id="case_runner_assets",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                route_asset_ids=[asset.asset_id],
                include_generated_code=False,
            )
        )
        self.assertFalse(service.get_case_state("case_runner_assets").generated_code.strip())
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_assets",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    save_passed_case=False,
                )
            )

        self.assertTrue(result.success)
        self.assertIn("Open Portal", str(captured.get("generated_code", "")))
        self.assertIn("Open Portal", service.get_case_state("case_runner_assets").generated_code)

    def test_runner_renders_generated_code_from_action_dsl_when_code_is_missing(self) -> None:
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_dsl_only",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    action_dsl=_dsl("Open Portal"),
                    save_passed_case=False,
                )
            )

        self.assertTrue(result.success)
        self.assertIn("Open Portal", str(captured.get("generated_code", "")))
        self.assertIn("@playwright/test", str(captured.get("generated_code", "")))
        self.assertIn("Open Portal", service.get_case_state("case_runner_dsl_only").generated_code)

    def test_runner_turns_invalid_action_dsl_into_recoverable_failure(self) -> None:
        service = AgentService(max_workers=1)
        invalid_action_dsl = '{"steps":[{"action":"unsupported_action","text":"Open Portal"}]}'

        with patch(
            "agent.service.run_runner_agent",
            side_effect=AssertionError("Playwright must not start with invalid Action DSL"),
        ):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_invalid_dsl",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    action_dsl=invalid_action_dsl,
                    generated_code_origin="action_dsl",
                    resolve_route_assets=False,
                    save_passed_case=False,
                )
            )

        self.assertFalse(result.success)
        self.assertIn("could not render", (result.error or "").lower())
        self.assertIn("Action DSL", result.error or "")

    def test_runner_normalizes_legacy_search_dsl_before_rendering(self) -> None:
        legacy_search_dsl = json.dumps(
            {
                "steps": [
                    {"action": "fill_field", "label": "搜索", "value": "乡村文旅"},
                    {"action": "click_text", "text": "搜索"},
                    {"action": "click_text", "text": "乡村文旅"},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        )
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_legacy_search",
                    instruction="搜索乡村文旅并打开结果。",
                    initial_url="https://example.test",
                    action_dsl=legacy_search_dsl,
                    save_passed_case=False,
                )
            )

        self.assertTrue(result.success)
        rendered = str(captured.get("generated_code", ""))
        self.assertIn("searchByLabel", rendered)
        self.assertNotIn("clickVisibleTextMaybeSwitchPage(page, '搜索')", rendered)

    def test_runner_normalizes_legacy_persisted_code_from_current_action_dsl(self) -> None:
        service = AgentService(max_workers=1)
        state = service._ensure_case_state(
            case_id="case_runner_legacy_code",
            instruction="Open the portal workbench.",
            initial_url="https://example.test",
        )
        service._update_case(
            state,
            stage="generated",
            message="legacy generated code",
            action_dsl=_dsl("Open Portal"),
            generated_code="// legacy generated code that must not be executed\nimport { test } from '@playwright/test';",
            generated_code_origin="",
        )
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_legacy_code",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    save_passed_case=False,
                )
            )

        self.assertTrue(result.success)
        rendered = str(captured.get("generated_code", ""))
        self.assertIn("Open Portal", rendered)
        self.assertNotIn("legacy generated code", rendered)
        self.assertEqual("action_dsl", service.get_case_state("case_runner_legacy_code").generated_code_origin)

    def test_runner_preserves_platform_edited_code(self) -> None:
        service = AgentService(max_workers=1)
        manual_code = "import { test } from '@playwright/test';\ntest('manual', async () => {});"
        service.save_generated_code(
            SaveGeneratedCodeRequest(
                case_id="case_runner_manual_code",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                generated_code=manual_code,
                action_dsl=_dsl("Open Portal"),
            )
        )
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            result = service.run_runner(
                RunnerRequest(
                    case_id="case_runner_manual_code",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    save_passed_case=False,
                )
            )

        self.assertTrue(result.success)
        self.assertEqual(manual_code, captured.get("generated_code"))

    def test_suite_run_pipeline_combines_generated_items_and_runs_once(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_runner_pipeline",
                source_requirement="Open portal and terminal.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open portal.",
                        end="Portal",
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                        status="generated",
                        plan_markdown="# Portal",
                        action_dsl=_dsl("Open Portal"),
                        generated_code="import { test } from '@playwright/test';\ntest('portal', async () => {});",
                    ),
                    RouteFragment(
                        route_id="open_terminal",
                        title="Open terminal",
                        instruction="Open terminal.",
                        depends_on_route="open_portal",
                        end="Terminal",
                        checkpoint=RouteCheckpoint(visible_texts=["Terminal"]),
                        status="generated",
                        plan_markdown="# Terminal",
                        action_dsl=_dsl("Open Terminal"),
                        generated_code="import { test } from '@playwright/test';\ntest('terminal', async () => {});",
                    ),
                ],
            )
        )
        captured: dict[str, object] = {"runner_calls": 0}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with patch("agent.service.run_runner_agent", side_effect=fake_runner_agent):
            response = service.start_suite_run(SuiteRunRequest(suite_id=suite.suite_id, pipeline_mode=True))
            service._futures[response.job_id].result(timeout=30)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertEqual("suite_pipeline", job.result["execution_mode"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertIn("Open Portal", str(captured["generated_code"]))
        self.assertIn("Open Terminal", str(captured["generated_code"]))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_direct_route_asset_reuse_skips_generation_but_runs_runner(self) -> None:
        goal = "Open the portal workbench."
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal workbench",
                instruction=goal,
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        captured: dict[str, object] = {}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_architect_agent", side_effect=AssertionError("Architect should be skipped")),
            patch("agent.service.run_planner_agent", side_effect=AssertionError("Planner should be skipped")),
            patch("agent.service.run_generator_agent", side_effect=AssertionError("Generator should be skipped")),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_full_direct",
                    instruction=goal,
                    initial_url="https://example.test",
                    direct_reuse_min_score=0.5,
                )
            )
            service._futures[response.job_id].result(timeout=5)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertTrue(job.result["success"])
        self.assertEqual("route_asset_direct_runner", job.result["items"][0]["execution_path"])
        self.assertEqual([asset.asset_id], job.result["items"][0]["route_asset_ids"])
        self.assertIn("Open Portal", str(captured.get("generated_code", "")))
        self.assertTrue(service.get_case_state("case_full_direct").runner_result["success"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_route_with_bound_asset_skips_planner_generator_even_below_match_threshold(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="登录并选择门户",
                instruction="使用手机号登录系统，并从首页选择政务门户入口",
                initial_url="https://example.test",
                end="已进入政务门户",
                checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                action_dsl=_dsl("政务门户"),
            )
        )
        captured: dict[str, object] = {}
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_bound_route_direct",
                source_requirement="登录并选择政务门户",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_select_portal",
                        title="登录并选择政务门户",
                        instruction="使用手机号和验证码登录系统，并在弹出的门户选择中选择政务门户",
                        depends_on_assets=[asset.asset_id],
                        end="已进入政务门户",
                        checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                    )
                ],
            )
        )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured.update(kwargs)
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_bound_route_direct", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_planner_agent", side_effect=AssertionError("Planner should be skipped for a bound route asset")),
            patch("agent.service.run_generator_agent", side_effect=AssertionError("Generator should be skipped for a bound route asset")),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="总目标包含登录、选择政务门户以及后续业务验证。",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_bound_route_direct",
                case_id="case_bound_route_direct",
                instruction="使用手机号和验证码登录系统，并在弹出的门户选择中选择政务门户",
                suite_id=suite.suite_id,
                item_id="login_and_select_portal",
                item_kind="route",
                route_asset_ids=[asset.asset_id],
            )

        self.assertEqual("route_asset_direct_runner", item["execution_path"])
        self.assertTrue(item["final_success"])
        self.assertEqual([asset.asset_id], item["route_asset_ids"])
        self.assertIn("政务门户", str(captured.get("generated_code", "")))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_ignores_bound_asset_with_conflicting_login_strategy(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="手机号登录并选择门户",
                instruction="使用手机号和验证码登录系统，并从首页选择政务门户入口",
                initial_url="https://example.test",
                end="已进入政务门户",
                checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                action_dsl=_phone_sms_login_dsl(),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_conflicting_login_asset",
                source_requirement="账号密码登录并选择政务门户",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_select_portal",
                        title="登录并选择政务门户",
                        instruction="验证码输入“1”，账号：“hwq”，密码：“admin123456!”，登录后选择政务门户。",
                        depends_on_assets=[asset.asset_id],
                        end="已进入政务门户",
                        checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                    )
                ],
            )
        )
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Use account/password login.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('x', async () => {});",
                action_dsl=_dsl("账号密码登录"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_conflicting_login_asset", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="验证码输入“1”，账号：“hwq”，密码：“admin123456!”，登录后选择政务门户。",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_conflicting_login_asset",
                case_id="case_conflicting_login_asset",
                instruction="验证码输入“1”，账号：“hwq”，密码：“admin123456!”，登录后选择政务门户。",
                suite_id=suite.suite_id,
                item_id="login_and_select_portal",
                item_kind="route",
                route_asset_ids=[asset.asset_id],
            )

        self.assertEqual("planner_generator_runner", item["execution_path"])
        self.assertTrue(item["final_success"])
        self.assertEqual([], item["route_asset_ids"])
        self.assertEqual("", captured.get("planner_setup_action_dsl"))
        self.assertEqual("", captured.get("generator_setup_action_dsl"))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_route_with_only_prerequisite_asset_keeps_planner_generator(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="登录并选择门户",
                instruction="使用手机号登录系统，并进入政务门户。",
                initial_url="https://example.test",
                end="已进入政务门户",
                checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                action_dsl=_dsl("政务门户"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_prereq_route",
                source_requirement="进入乡村文旅",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="search_and_enter_rural_tourism",
                        title="搜索并进入乡村文旅票务模块",
                        instruction="在政务门户首页搜索栏搜索“乡村文旅”，并点击进入该模块",
                        depends_on_assets=[asset.asset_id],
                        end="已进入乡村文旅票务窗口",
                        checkpoint=RouteCheckpoint(visible_texts=["乡村文旅", "票务系统"]),
                    )
                ],
            )
        )
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Search rural tourism.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(success=True, code="import { test } from '@playwright/test';\ntest('x', async () => {});", action_dsl=_dsl("乡村文旅"))

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_prereq_route_plans", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="进入乡村文旅。",
                    initial_url="https://example.test",
                    direct_reuse_min_score=0.68,
                ),
                job_id="job_prereq_route_plans",
                case_id="case_prereq_route_plans",
                instruction="在政务门户首页搜索栏搜索“乡村文旅”，并点击进入该模块",
                suite_id=suite.suite_id,
                item_id="search_and_enter_rural_tourism",
                item_kind="route",
                route_asset_ids=[asset.asset_id],
            )

        self.assertEqual("planner_generator_runner", item["execution_path"])
        self.assertTrue(item["final_success"])
        self.assertIn("政务门户", str(captured.get("planner_setup_action_dsl", "")))
        self.assertIn("政务门户", str(captured.get("generator_setup_action_dsl", "")))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_partial_route_asset_reuse_feeds_setup_to_planner_and_generator(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Verify terminal page.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(success=True, code="import { test } from '@playwright/test';\ntest('x', async () => {});", action_dsl=_dsl("Terminal"))

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_full_partial", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Verify the terminal page after the portal is open.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=0.99,
                ),
                job_id="job_full_partial",
                case_id="case_full_partial",
                instruction="Verify the terminal page after the portal is open.",
                item_kind="draft",
                route_asset_ids=[asset.asset_id],
            )

        self.assertEqual("planner_generator_runner", item["execution_path"])
        self.assertTrue(item["final_success"])
        self.assertIn("Open Portal", str(captured.get("planner_setup_action_dsl", "")))
        self.assertIn("Open Portal", str(captured.get("generator_setup_action_dsl", "")))
        self.assertTrue(service.get_case_state("case_full_partial").runner_result["success"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_recovers_from_transient_planner_mcp_failure_with_assets(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        save_job_state(JobState(job_id="job_planner_recovery", kind="full_agent"))
        captured: dict[str, object] = {"planner_calls": 0, "generator_calls": 0, "runner_calls": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            return PlannerRunResult(
                success=False,
                plan_markdown="",
                error=(
                    "A Planner/Playwright MCP operation timed out while exploring the page. "
                    "This usually means the browser tool was waiting on a stale element."
                ),
                connected=False,
                tool_names=[],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            captured["approved_plan"] = kwargs.get("approved_plan")
            captured["setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code("planner recovery", "Terminal"),
                action_dsl=_dsl("Open Portal", "Open Terminal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="From the portal workbench, open \"Terminal\".",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                    allow_planner_recovery_fallback=True,
                ),
                job_id="job_planner_recovery",
                case_id="case_planner_recovery",
                instruction="From the portal workbench, open \"Terminal\".",
                item_kind="draft",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(2, captured["planner_calls"])
        self.assertEqual(1, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertTrue(item["planner_recovery_used"])
        self.assertIn("Live Planner exploration did not complete", str(captured["approved_plan"]))
        self.assertIn("Open Portal", str(captured["setup_action_dsl"]))
        job = service.get_job_status("job_planner_recovery")
        self.assertTrue(job.artifact_refs["planner_recovery_used"])
        self.assertTrue(any("恢复计划" in item.message for item in job.events))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_setup_blocker_reexplores_without_bad_setup_and_marks_asset_unhealthy(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        save_job_state(JobState(job_id="job_setup_reexplore", kind="full_agent"))
        captured: dict[str, object] = {"planner_setups": [], "generator_setups": [], "runner_calls": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            if kwargs.get("setup_action_dsl"):
                return PlannerRunResult(
                    success=False,
                    plan_markdown="",
                    error="Planner setup could not verify URL contains '#/workbench/index'.",
                )
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Explore from start.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('full', async () => {});",
                action_dsl=_dsl("Open Portal", "Open Terminal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="From the portal workbench, open \"Terminal\".",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_setup_reexplore",
                case_id="case_setup_reexplore",
                instruction="From the portal workbench, open \"Terminal\".",
                item_kind="draft",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(2, len(captured["planner_setups"]))  # type: ignore[arg-type]
        self.assertIn("Open Portal", captured["planner_setups"][0])  # type: ignore[index]
        self.assertEqual("", captured["planner_setups"][1])  # type: ignore[index]
        self.assertEqual([""], captured["generator_setups"])
        self.assertEqual(1, captured["runner_calls"])
        loaded = route_assets.load_route_asset(asset.asset_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(route_assets.ROUTE_ASSET_VALIDATION_FAILED, loaded.health)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_login_setup_blocker_reexplores_with_global_auth_context_for_route_tail(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Phone login and portal",
                instruction="Use phone SMS login and open the government portal.",
                initial_url="https://example.test",
                end="Government portal",
                checkpoint=RouteCheckpoint(visible_texts=["Government Portal"]),
                action_dsl=json.dumps(
                    {
                        "steps": [
                            {"action": "login_with_fields", "username": "13800000000", "smsCode": "123456"},
                            {"action": "click_text", "text": "Government Portal"},
                        ]
                    },
                    ensure_ascii=False,
                ),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_login_setup_reexplore",
                source_requirement=(
                    "Use phone SMS login with phone 13800000000 and verification code 123456, "
                    "open the government portal, then search and enter rural tourism."
                ),
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="search_and_enter_rural_tourism",
                        title="Search rural tourism",
                        instruction="From the government portal home page, search rural tourism and enter the ticketing module.",
                        depends_on_assets=[asset.asset_id],
                        end="Rural tourism ticketing",
                        checkpoint=RouteCheckpoint(visible_texts=["Rural tourism", "Ticketing"]),
                    )
                ],
            )
        )
        save_job_state(JobState(job_id="job_login_setup_reexplore", kind="full_agent"))
        captured: dict[str, object] = {
            "planner_setups": [],
            "planner_instructions": [],
            "generator_setups": [],
            "generator_instructions": [],
            "runner_calls": 0,
        }

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            captured["planner_instructions"].append(str(kwargs.get("instruction") or ""))  # type: ignore[index, union-attr]
            if kwargs.get("setup_action_dsl"):
                return PlannerRunResult(
                    success=False,
                    plan_markdown="",
                    error="Planner setup submitted login_with_fields but the post-setup snapshot still looks like a login form.",
                )
            return PlannerRunResult(
                success=True,
                plan_markdown="# Plan\n\n- Use phone SMS login, open the portal, search rural tourism, and enter ticketing.",
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            captured["generator_instructions"].append(str(kwargs.get("instruction") or ""))  # type: ignore[index, union-attr]
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('fresh full route', async () => {});",
                action_dsl=json.dumps(
                    {
                        "steps": [
                            {"action": "login_with_fields", "username": "13800000000", "smsCode": "123456"},
                            {"action": "click_text", "text": "Government Portal"},
                            {"action": "search", "label": "Search", "value": "Rural tourism"},
                            {"action": "click_text", "text": "Rural tourism"},
                        ]
                    },
                    ensure_ascii=False,
                ),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            captured["runner_runtime_env"] = kwargs.get("runtime_env")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_login_setup_reexplore",
                case_id="case_login_setup_reexplore",
                instruction="From the government portal home page, search rural tourism and enter the ticketing module.",
                suite_id=suite.suite_id,
                item_id="search_and_enter_rural_tourism",
                item_kind="route",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(2, len(captured["planner_setups"]))  # type: ignore[arg-type]
        self.assertTrue(_action_dsl_requires_login(captured["planner_setups"][0]))  # type: ignore[arg-type, index]
        self.assertEqual("", captured["planner_setups"][1])  # type: ignore[index]
        self.assertIn("13800000000", captured["planner_instructions"][1])  # type: ignore[index]
        self.assertIn("rural tourism", str(captured["planner_instructions"][1]).lower())  # type: ignore[index]
        self.assertEqual([""], captured["generator_setups"])
        self.assertIn("complete executable path", str(captured["generator_instructions"][0]))
        self.assertIn("login_with_fields", str(captured["generator_instructions"][0]))
        self.assertEqual(1, captured["runner_calls"])
        self.assertIn("process.env.TEST_PHONE", str(captured.get("runner_generated_code", "")))
        self.assertIn("process.env.TEST_SMS_CODE", str(captured.get("runner_generated_code", "")))
        self.assertNotIn("13800000000", str(captured.get("runner_generated_code", "")))
        self.assertNotIn("123456", str(captured.get("runner_generated_code", "")))
        self.assertEqual("13800000000", captured["runner_runtime_env"]["TEST_PHONE"])  # type: ignore[index]
        self.assertEqual("123456", captured["runner_runtime_env"]["TEST_SMS_CODE"])  # type: ignore[index]
        loaded = route_assets.load_route_asset(asset.asset_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(route_assets.ROUTE_ASSET_VALIDATION_FAILED, loaded.health)

    def test_full_agent_recovers_from_transient_planner_mcp_failure_without_assets(self) -> None:
        save_job_state(JobState(job_id="job_planner_recovery_no_assets", kind="full_agent"))
        captured: dict[str, object] = {"planner_calls": 0, "generator_calls": 0, "runner_calls": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            return PlannerRunResult(
                success=False,
                plan_markdown="",
                error="A Planner/Playwright MCP operation timed out while exploring the page.",
                connected=False,
                tool_names=[],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            captured["approved_plan"] = kwargs.get("approved_plan")
            captured["setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('tail', async () => {});",
                action_dsl=_dsl("Terminal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="登录后打开 \"Terminal\" 页面。",
                    initial_url="https://example.test",
                    allow_planner_recovery_fallback=True,
                ),
                job_id="job_planner_recovery_no_assets",
                case_id="case_planner_recovery_no_assets",
                instruction="登录后打开 \"Terminal\" 页面。",
                item_kind="case",
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(2, captured["planner_calls"])
        self.assertEqual(1, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertTrue(item["planner_recovery_used"])
        self.assertEqual("", captured["setup_action_dsl"])
        self.assertIn("It is not live page evidence", str(captured["approved_plan"]))

    def test_planner_stage_failure_does_not_start_an_inner_retry(self) -> None:
        save_job_state(JobState(job_id="job_planner_preserves_outer_evidence", kind="full_agent"))
        planner_feedback: list[str] = []

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            planner_feedback.append(str(kwargs.get("revision_feedback") or ""))
            if len(planner_feedback) == 1:
                return PlannerRunResult(success=False, error="Planner returned an empty plan.")
            return PlannerRunResult(success=True, plan_markdown="# Recovered plan\n\n- Open the visible target.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code("planner evidence recovery", "Visible target"),
                action_dsl=_dsl("Visible target"),
            )

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", return_value=RunnerResult(success=True, summary="PASS")),
        ):
            item = service._run_full_agent_item_once(
                request=FullAgentRunRequest(
                    instruction="Open the visible target.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    allow_planner_recovery_fallback=True,
                ),
                job_id="job_planner_preserves_outer_evidence",
                case_id="case_planner_preserves_outer_evidence",
                instruction="Open the visible target.",
                contract_recovery_feedback=(
                    "INTERNAL_RECOVERY_ROUND=2\n"
                    "active_page_url=https://example.test/already-correct\n"
                    "previous_active_page_snapshot=- heading 'Visible target'"
                ),
            )

        self.assertFalse(item["final_success"])
        self.assertEqual(1, len(planner_feedback))
        self.assertIn("active_page_url=https://example.test/already-correct", planner_feedback[0])
        self.assertEqual("Planner", item["failed_stage"])
        self.assertEqual([], item["planner_stage_recovery_attempts"])

    def test_generator_stage_failure_enters_success_first_proposal_recovery(self) -> None:
        save_job_state(JobState(job_id="job_generator_retry_evidence", kind="full_agent"))
        generator_plans: list[str] = []
        verify_flags: list[bool] = []

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(
                success=True,
                plan_markdown="# Plan\n\n- Use login_with_fields and open Northstar Workspace.",
                planner_live_observed=False,
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            generator_plans.append(str(kwargs.get("approved_plan") or ""))
            verify_flags.append(bool(kwargs.get("verify_with_runner")))
            if len(generator_plans) == 1:
                return GeneratedTestResult(
                    success=False,
                    error="Final Action DSL validation rejected a missing destination transition.",
                )
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code("generator evidence recovery", "Northstar Workspace"),
                action_dsl=_username_password_login_dsl(),
            )

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", return_value=RunnerResult(success=True, summary="PASS")),
        ):
            item = service._run_full_agent_item_once(
                request=FullAgentRunRequest(
                    instruction="Login and open Northstar Workspace.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    generator_live_verify=True,
                ),
                job_id="job_generator_retry_evidence",
                case_id="case_generator_retry_evidence",
                instruction="Login and open Northstar Workspace.",
            )

        self.assertTrue(item["final_success"])
        self.assertEqual([False, False], verify_flags)
        self.assertEqual(2, len(generator_plans))
        self.assertEqual("", item["failed_stage"])
        self.assertEqual(1, len(item["generator_stage_recovery_attempts"]))
        self.assertEqual("proposal_gate", item["generator_stage_recovery_attempts"][0]["stage"])
        self.assertFalse(item["generator_stage_recovery_attempts"][0]["runner_consumed"])
        self.assertEqual(1, len(item["auto_recovery_attempts"]))
        self.assertEqual(2, len(item["proposal_attempts"]))
        self.assertFalse(item["proposal_attempts"][0]["accepted"])
        self.assertTrue(item["proposal_attempts"][1]["accepted"])

    def test_full_agent_blocks_planner_recovery_by_default(self) -> None:
        save_job_state(JobState(job_id="job_planner_recovery_disabled", kind="full_agent"))
        captured: dict[str, object] = {"planner_calls": 0, "generator_calls": 0, "runner_calls": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            return PlannerRunResult(
                success=False,
                plan_markdown="",
                error="A Planner/Playwright MCP operation timed out while exploring the page.",
                connected=False,
                tool_names=[],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            return GeneratedTestResult(success=True, code="should not run", action_dsl=_dsl("Terminal"))

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="登录后打开 \"Terminal\" 页面。",
                    initial_url="https://example.test",
                    allow_planner_recovery_fallback=False,
                ),
                job_id="job_planner_recovery_disabled",
                case_id="case_planner_recovery_disabled",
                instruction="登录后打开 \"Terminal\" 页面。",
                item_kind="case",
            )

        self.assertFalse(item["final_success"])
        self.assertEqual(2, captured["planner_calls"])
        self.assertEqual(0, captured["generator_calls"])
        self.assertEqual(0, captured["runner_calls"])
        self.assertFalse(item["planner_recovery_used"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_suite_pipeline_filters_stale_sms_asset_when_global_goal_requires_password_login(self) -> None:
        stale_sms_asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Mobile SMS login and open portal",
                instruction="Use mobile SMS login, then open the government portal.",
                initial_url="https://example.test",
                end="Government portal",
                checkpoint=RouteCheckpoint(visible_texts=["Government Portal", "Workbench"]),
                action_dsl=_phone_sms_login_dsl(),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_auth_context",
                source_requirement=(
                    "Login with account hwq, password admin123456!, captcha 1. "
                    "After login open the government portal, then open Information Service."
                ),
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_portal_access",
                        title="Login and enter portal",
                        instruction="Use the specified credentials and verify the portal workbench opens.",
                        end="Government portal workbench",
                        checkpoint=RouteCheckpoint(
                            visible_texts=["Government Portal", "Workbench"],
                            notes="Credentials are account hwq, password admin123456!, captcha 1.",
                        ),
                    ),
                    RouteFragment(
                        route_id="portal_to_info_service",
                        title="Open information service",
                        instruction="From the government portal workbench, open Information Service.",
                        depends_on_route="login_and_portal_access",
                        depends_on_assets=[stale_sms_asset.asset_id],
                        end="Information Service",
                        checkpoint=RouteCheckpoint(visible_texts=["Information Service"]),
                    ),
                ],
            )
        )
        captured: dict[str, object] = {
            "planner_setups": [],
            "generator_setups": [],
            "runner_calls": 0,
        }

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Continue from the current checkpoint.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            call_index = len(captured["generator_setups"])  # type: ignore[arg-type]
            action_dsl = _dsl("Account password login") if call_index == 1 else _dsl("Open Information Service")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('segment', async () => {});",
                action_dsl=action_dsl,
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS", report_path="")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_pipeline_auth_context", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_pipeline_auth_context",
                suite=suite,
                requested_case_id="case_pipeline_auth_context",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertEqual([], result["items"][0]["route_asset_ids"])
        self.assertEqual([], result["items"][1]["route_asset_ids"])
        planner_setups = captured["planner_setups"]
        self.assertEqual("", planner_setups[0])  # type: ignore[index]
        self.assertIn("Account password login", planner_setups[1])  # type: ignore[index]
        self.assertNotIn("13800000000", "\n".join(planner_setups))  # type: ignore[arg-type]
        self.assertNotIn(stale_sms_asset.asset_id, str(result))
        self.assertNotIn("13800000000", str(captured.get("runner_generated_code", "")))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_platform_password_login_runtime_contract_filters_stale_sms_asset(self) -> None:
        stale_sms_asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Mobile SMS login and open portal",
                instruction="Use mobile SMS login, then open the government portal.",
                initial_url="https://example.test",
                end="Government portal",
                checkpoint=RouteCheckpoint(visible_texts=["Government Portal"]),
                action_dsl=_phone_sms_login_dsl(),
            )
        )
        captured: dict[str, object] = {
            "planner_instruction": "",
            "generator_instruction": "",
            "runner_generated_code": "",
        }

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_instruction"] = kwargs.get("instruction")
            return PlannerRunResult(
                success=True,
                plan_markdown=(
                    "# Plan\n\n"
                    "- Use account/password login with TEST_USERNAME, TEST_PASSWORD, and TEST_CAPTCHA.\n"
                    "- Open the government portal."
                ),
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_instruction"] = kwargs.get("instruction")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('password-login', async () => {});",
                action_dsl=_username_password_login_dsl(),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_platform_password_contract", kind="full_agent"))
        with (
            patch.dict(
                "os.environ",
                {
                    "TEST_AUTH_STRATEGY": "password_login",
                    "TEST_USERNAME": "hwq",
                    "TEST_PASSWORD": "secret",
                    "TEST_CAPTCHA": "1",
                },
                clear=False,
            ),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open the government portal.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_platform_password_contract",
                case_id="case_platform_password_contract",
                instruction="Open the government portal.",
                item_kind="direct_case",
                route_asset_ids=[stale_sms_asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertEqual([], item["route_asset_ids"])
        self.assertIn("platform_auth_strategy=password_login", str(captured["planner_instruction"]))
        self.assertIn("platform_auth_strategy=password_login", str(captured["generator_instruction"]))
        self.assertNotIn("13800000000", str(captured["runner_generated_code"]))
        self.assertIn("process.env.TEST_USERNAME", str(captured["runner_generated_code"]))
        self.assertIn("process.env.TEST_PASSWORD", str(captured["runner_generated_code"]))
        self.assertIn("process.env.TEST_CAPTCHA", str(captured["runner_generated_code"]))

    def test_suite_pipeline_filters_stale_account_setup_when_global_goal_requires_phone_sms_login(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_phone_auth_context",
                source_requirement=(
                    "Use phone SMS login with phone 13800000000 and verification code 123456. "
                    "After login open the government portal, then open Information Service."
                ),
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_portal_access",
                        title="Phone login and enter portal",
                        instruction="Use phone SMS login and verify the portal workbench opens.",
                        end="Government portal workbench",
                        checkpoint=RouteCheckpoint(
                            visible_texts=["Government Portal", "Workbench"],
                            notes="Phone 13800000000, verification code 123456.",
                        ),
                    ),
                    RouteFragment(
                        route_id="portal_to_info_service",
                        title="Open information service",
                        instruction="From the government portal workbench, open Information Service.",
                        depends_on_route="login_and_portal_access",
                        end="Information Service",
                        checkpoint=RouteCheckpoint(visible_texts=["Information Service"]),
                    ),
                ],
            )
        )
        captured: dict[str, object] = {
            "planner_setups": [],
            "generator_setups": [],
            "runner_calls": 0,
        }

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Continue from the current checkpoint.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setups"].append(str(kwargs.get("setup_action_dsl") or ""))  # type: ignore[index, union-attr]
            call_index = len(captured["generator_setups"])  # type: ignore[arg-type]
            action_dsl = _username_password_login_dsl() if call_index == 1 else _dsl("Open Information Service")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('segment', async () => {});",
                action_dsl=action_dsl,
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS", report_path="")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_pipeline_phone_auth_context", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_pipeline_phone_auth_context",
                suite=suite,
                requested_case_id="case_pipeline_phone_auth_context",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual(1, captured["runner_calls"])
        planner_setups = captured["planner_setups"]
        generator_setups = captured["generator_setups"]
        self.assertEqual("", planner_setups[0])  # type: ignore[index]
        self.assertEqual("", planner_setups[1])  # type: ignore[index]
        self.assertEqual("", generator_setups[1])  # type: ignore[index]
        self.assertNotIn("TEST_USERNAME", str(captured.get("runner_generated_code", "")))
        self.assertNotIn("hwq", str(captured.get("runner_generated_code", "")))

    def test_suite_pipeline_auth_segments_do_not_live_verify_or_reexplore_login_setup(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_auth_no_loop",
                source_requirement=(
                    "Use phone SMS login with phone 13800000000 and verification code 123456, "
                    "open the portal, then open ticket orders."
                ),
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_portal",
                        title="Login and portal",
                        instruction="Use phone SMS login and open the government portal.",
                        end="Government portal",
                        checkpoint=RouteCheckpoint(visible_texts=["Government Portal"]),
                    ),
                    RouteFragment(
                        route_id="open_orders",
                        title="Open orders",
                        instruction="From the government portal, open ticket orders.",
                        depends_on_route="login_and_portal",
                        end="Ticket orders",
                        checkpoint=RouteCheckpoint(visible_texts=["Orders"]),
                    ),
                ],
            )
        )
        captured: dict[str, object] = {
            "planner_setups": [],
            "planner_reexplore_flags": [],
            "generator_verify_flags": [],
            "runner_calls": 0,
        }

        def fake_run_planner(request: PlannerRequest, *, job_id: str = "") -> PlannerRunResult:
            captured["planner_setups"].append(request.setup_action_dsl)  # type: ignore[index, union-attr]
            captured["planner_reexplore_flags"].append(request.allow_setup_failure_reexplore)  # type: ignore[index, union-attr]
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Continue from the prepared state.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_verify_flags"].append(kwargs.get("verify_with_runner"))  # type: ignore[index, union-attr]
            call_index = len(captured["generator_verify_flags"])  # type: ignore[arg-type]
            action_dsl = _phone_sms_login_dsl() if call_index == 1 else _dsl("Open Orders")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('segment', async () => {});",
                action_dsl=action_dsl,
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            captured["runner_runtime_env"] = kwargs.get("runtime_env")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_pipeline_auth_no_loop", kind="full_agent"))
        with (
            patch.object(service, "run_planner", side_effect=fake_run_planner),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_pipeline_auth_no_loop",
                suite=suite,
                requested_case_id="case_pipeline_auth_no_loop",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertEqual([False, False], captured["generator_verify_flags"])
        planner_setups = captured["planner_setups"]
        self.assertEqual("", planner_setups[0])  # type: ignore[index]
        self.assertTrue(_action_dsl_requires_login(planner_setups[1]))  # type: ignore[arg-type, index]
        self.assertEqual([True, True], captured["planner_reexplore_flags"])
        self.assertIn("process.env.TEST_PHONE", str(captured.get("runner_generated_code", "")))
        self.assertIn("process.env.TEST_SMS_CODE", str(captured.get("runner_generated_code", "")))
        self.assertNotIn("13800000000", str(captured.get("runner_generated_code", "")))
        self.assertNotIn("123456", str(captured.get("runner_generated_code", "")))
        self.assertEqual("13800000000", captured["runner_runtime_env"]["TEST_PHONE"])  # type: ignore[index]
        self.assertEqual("123456", captured["runner_runtime_env"]["TEST_SMS_CODE"])  # type: ignore[index]

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_suite_pipeline_reuses_prefix_and_runs_runner_once(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_reuse",
                source_requirement="Open portal and then open terminal page.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal workbench.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal workbench",
                        checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                    ),
                    RouteFragment(
                        route_id="open_terminal",
                        title="Open terminal page",
                        instruction="From the portal workbench, open the terminal page.",
                        depends_on_route="open_portal",
                        end="Terminal page",
                        checkpoint=RouteCheckpoint(visible_texts=["Terminal"]),
                    ),
                ],
            )
        )
        captured: dict[str, object] = {"runner_calls": 0, "planner_calls": 0, "generator_calls": 0}

        async def fake_architect_agent(**kwargs: object) -> object:
            return type(
                "ArchitectResult",
                (),
                {
                    "success": True,
                    "summary": "suite",
                    "suite_id": suite.suite_id,
                    "suite": suite,
                    "raw_output": "",
                    "steps": [],
                    "error": None,
                    "model_dump": lambda self: {
                        "success": True,
                        "summary": "suite",
                        "suite_id": suite.suite_id,
                        "suite": suite.model_dump(),
                        "raw_output": "",
                        "steps": [],
                        "error": None,
                    },
                },
            )()

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            captured["planner_explorer_enabled"] = kwargs.get("explorer_enabled")
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Open terminal.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            captured["generator_verify_with_runner"] = kwargs.get("verify_with_runner")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('tail', async () => {});",
                action_dsl=_dsl("Open Terminal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_pipeline_reuse",
                    instruction="Open portal and then open terminal page.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                    suite_pipeline_mode=True,
                    auto_recovery_max_cycles=1,
                    recovery_max_proposals_per_failure=1,
                )
            )
            service._futures[response.job_id].result(timeout=5)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertEqual("suite_pipeline", job.result["execution_mode"])
        self.assertEqual(2, len(job.result["items"]))
        self.assertEqual("route_asset_pipeline_segment", job.result["items"][0]["execution_path"])
        self.assertEqual("planner_generator_pipeline_segment", job.result["items"][1]["execution_path"])
        self.assertEqual(1, captured["planner_calls"])
        self.assertEqual(1, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertIn("Open Portal", str(captured["planner_setup_action_dsl"]))
        self.assertIn("Open Portal", str(captured["generator_setup_action_dsl"]))
        self.assertTrue(captured["planner_explorer_enabled"])
        self.assertTrue(captured["generator_verify_with_runner"])
        self.assertIn("Open Portal", str(captured["runner_generated_code"]))
        self.assertIn("Open Terminal", str(captured["runner_generated_code"]))
        first_state = service.get_case_state("case_pipeline_reuse")
        self.assertTrue(first_state.runner_result["success"])
        self.assertTrue(Path(str(job.result["asset_library_path"])).is_file())
        self.assertTrue(job.result["auto_saved_route_asset_ids"])
        self.assertEqual(1, len(job.result["auto_saved_route_asset_ids"]))
        self.assertEqual(
            len(job.result["auto_saved_route_asset_ids"]),
            job.artifact_refs["auto_saved_route_asset_count"],
        )
        self.assertTrue(Path(job.artifact_refs["auto_saved_route_assets"][0]["path"]).is_file())
        promoted = route_assets.load_route_asset(str(job.result["auto_saved_route_asset_ids"][0]))
        self.assertIsNotNone(promoted)
        assert promoted is not None
        self.assertEqual([asset.asset_id], promoted.depends_on_assets)
        promoted_plan = parse_action_plan_json(promoted.action_dsl)
        self.assertEqual(["Open Terminal"], [step.text for step in promoted_plan.steps])
        composed_plan = parse_action_plan_json(route_assets.compose_asset_action_dsl([promoted.asset_id]))
        self.assertEqual(["Open Portal", "Open Terminal"], [step.text for step in composed_plan.steps])
        pipeline_chain_path = Path(str(job.result["pipeline_chain_path"]))
        self.assertTrue(pipeline_chain_path.is_file())
        pipeline_chain = json.loads(pipeline_chain_path.read_text(encoding="utf-8"))
        self.assertEqual("suite_pipeline", pipeline_chain["execution_mode"])
        self.assertEqual(job.result["auto_saved_route_asset_ids"], pipeline_chain["auto_saved_route_asset_ids"])
        self.assertEqual("full_flow", pipeline_chain["chain"][0]["reuse_role"])
        self.assertEqual("nearest_parent_asset", pipeline_chain["chain"][1]["reuse_role"])
        self.assertIn(asset.asset_id, pipeline_chain["chain"][0]["route_asset_ids"])
        self.assertGreater(pipeline_chain["chain"][1]["setup_action_dsl_step_count"], 0)
        self.assertTrue(job.result["pipeline_code_verified"])
        verified_paths = job.artifact_refs["verified_playwright_code_paths"]
        self.assertEqual(1, len(verified_paths))
        self.assertTrue(Path(verified_paths[0]).is_file())
        from agent.mcp_server import get_job_status as mcp_get_job_status

        with patch("agent.mcp_server.get_default_service", return_value=service):
            mcp_job = mcp_get_job_status(response.job_id)
        self.assertEqual(verified_paths, mcp_job["artifact_refs"]["verified_playwright_code_paths"])
        self.assertEqual(verified_paths[0], mcp_job["artifact_refs"]["final_generated_code_path"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_platform_ephemeral_suite_ignores_cross_origin_and_does_not_mutate_global_assets(self) -> None:
        existing_asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Existing tenant route",
                instruction="Open a tenant-specific portal.",
                initial_url="https://other.example.test",
                end="Tenant portal",
                checkpoint=RouteCheckpoint(visible_texts=["Tenant Portal"]),
                action_dsl=_dsl("Open Existing Tenant Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_platform_isolated",
                source_requirement="Open the isolated platform page.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_isolated_page",
                        title="Open isolated page",
                        instruction="Open the isolated platform page.",
                        depends_on_assets=[existing_asset.asset_id],
                        end="Isolated page",
                        checkpoint=RouteCheckpoint(visible_texts=["Isolated"]),
                    )
                ],
            )
        )
        captured: dict[str, object] = {
            "architect_isolated_context": False,
            "planner_calls": 0,
            "generator_calls": 0,
            "runner_calls": 0,
        }

        async def fake_architect_agent(**kwargs: object) -> TestArchitectResult:
            captured["architect_isolated_context"] = kwargs.get("isolated_context") is True
            return TestArchitectResult(
                success=True,
                summary="isolated suite",
                suite_id=suite.suite_id,
                suite=suite,
            )

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(
                success=True,
                plan_markdown="# Plan\n\n- Open the isolated page.",
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            captured["generator_verify_with_runner"] = kwargs.get("verify_with_runner")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('isolated', async () => {});",
                action_dsl=_dsl("Open Isolated Page"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch(
                "agent.service.write_route_asset_library_index",
                side_effect=AssertionError("platform run must not write the global asset index"),
            ),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_platform_isolated",
                    instruction="Open the isolated platform page.",
                    initial_url="https://example.test",
                    platform_ephemeral=True,
                    suite_pipeline_mode=True,
                )
            )
            service._futures[response.job_id].result(timeout=5)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertTrue(job.result["success"])
        self.assertTrue(captured["architect_isolated_context"])
        self.assertEqual(1, captured["planner_calls"])
        self.assertEqual(1, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertEqual("", captured["planner_setup_action_dsl"])
        self.assertEqual("", captured["generator_setup_action_dsl"])
        self.assertIs(captured["generator_verify_with_runner"], True)
        self.assertNotIn("Open Existing Tenant Portal", str(captured["runner_generated_code"]))
        self.assertIn("Open Isolated Page", str(captured["runner_generated_code"]))
        self.assertEqual("planner_generator_pipeline_segment", job.result["items"][0]["execution_path"])
        self.assertEqual([], job.result["items"][0]["route_asset_ids"])
        self.assertEqual([], job.result["auto_saved_route_asset_ids"])
        self.assertNotIn("asset_library_path", job.result)
        assets_after = route_assets.route_asset_library_snapshot(include_archived=True)
        self.assertEqual(
            [existing_asset.asset_id],
            [asset["asset_id"] for asset in assets_after["nodes"]],
        )

    def test_single_case_definition_gap_exhausts_proposals_without_starting_runner(self) -> None:
        """A persistently partial flow uses Proposal budget but never reaches Runner."""

        instruction = (
            '## Case Information\n'
            'Number: TC-0004\n'
            'Name: Buy and refund ticket\n'
            'Description: Click "Buy", then refund the newly purchased ticket, '
            'and verify "Refunded".\n'
            '## Preconditions\n'
            'Source case: TC-0003; open the portal.\n'
        )
        captured = {"planner_calls": 0, "generator_calls": 0, "runner_calls": 0}

        async def fake_planner_agent(**_: object) -> PlannerRunResult:
            captured["planner_calls"] += 1
            return PlannerRunResult(
                success=True,
                plan_markdown=(
                    '# Generator-Compatible Action Outline\n'
                    '- click_text Buy\n'
                    '- click_text Refund\n'
                    '- expect_text_visible Refunded\n'
                ),
            )

        async def fake_generator_agent(**_: object) -> GeneratedTestResult:
            captured["generator_calls"] += 1
            # Simulate the observed defect: Generator emits only the first
            # click while still returning executable code and success=True.
            return GeneratedTestResult(
                success=True,
                summary="Generated only the first business action.",
                code=(
                    "import { test } from '@playwright/test';\n"
                    "test('partial', async ({ page }) => { await page.getByText('Buy').click(); });\n"
                ),
                action_dsl=_dsl("Buy"),
            )

        def fake_runner_agent(**_: object) -> RunnerResult:
            captured["runner_calls"] += 1
            raise AssertionError("Runner must not start for an incomplete case definition")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_case_definition_gate", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction=instruction,
                    initial_url="https://example.test",
                    platform_ephemeral=True,
                    auto_heal=True,
                    closed_loop_required=True,
                ),
                job_id="job_case_definition_gate",
                case_id="case_case_definition_gate",
                instruction=instruction,
            )

        self.assertFalse(item["final_success"])
        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", item["terminal_status"])
        self.assertEqual(1, item["closed_loop_rounds"])
        self.assertNotIn("closed_loop_stop_reason", item)
        self.assertEqual(1, captured["planner_calls"])
        # The initial partial output plus two recovery requests prove the same
        # unusable behavior. Rotating more strategy labels is not progress.
        self.assertEqual(3, captured["generator_calls"])
        self.assertEqual(0, captured["runner_calls"])
        self.assertTrue(item["semantic_contract_gaps"])
        self.assertIn('业务动作“refund”', item["semantic_contract_gaps"])
        self.assertIn("Refunded", item["semantic_contract_gaps"])
        self.assertTrue(item["report_steps"])
        job = service.get_job_status("job_case_definition_gate", include_large_artifacts=True)
        self.assertEqual("case_definition_validation_failed", job.artifact_refs["failure_category"])

    def test_static_generator_coverage_gap_recovers_before_first_runner(self) -> None:
        instruction = 'Click "Open" for row "7" and verify "Details".'
        captured: dict[str, object] = {
            "planner_calls": 0,
            "generator_calls": 0,
            "runner_calls": 0,
            "approved_plans": [],
        }

        async def fake_planner_agent(**_: object) -> PlannerRunResult:
            captured["planner_calls"] = int(captured["planner_calls"]) + 1
            return PlannerRunResult(
                success=True,
                plan_markdown='# Plan\n- Click "Open" for row "7" and verify "Details".',
                planner_live_observed=True,
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] = int(captured["generator_calls"]) + 1
            plans = captured["approved_plans"]
            assert isinstance(plans, list)
            plans.append(str(kwargs.get("approved_plan") or ""))
            if int(captured["generator_calls"]) == 1:
                return GeneratedTestResult(
                    success=True,
                    code=_executable_mock_code("partial row flow", "Details"),
                    action_dsl=_dsl("Details"),
                )
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code("complete row flow", "Open", "7", "Details"),
                action_dsl=_dsl("Open", "7", "Details"),
            )

        def fake_runner_agent(**_: object) -> RunnerResult:
            captured["runner_calls"] = int(captured["runner_calls"]) + 1
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_static_checkpoint", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction=instruction,
                    initial_url="https://example.test",
                    platform_ephemeral=True,
                    auto_heal=True,
                    closed_loop_required=True,
                    closed_loop_max_rounds=3,
                ),
                job_id="job_static_checkpoint",
                case_id="case_static_checkpoint",
                instruction=instruction,
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(1, captured["planner_calls"])
        self.assertEqual(2, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        self.assertNotIn("_planner_checkpoint", item)
        approved_plans = captured["approved_plans"]
        assert isinstance(approved_plans, list)
        self.assertEqual(2, len(approved_plans))
        self.assertEqual("PASSED", item["terminal_status"])
        self.assertEqual(1, item["closed_loop_rounds"])
        self.assertEqual(1, len(item["auto_recovery_attempts"]))

    def test_model_provider_failure_does_not_restart_page_exploration_round(self) -> None:
        calls = {"planner": 0}

        async def unavailable_planner(**_: object) -> PlannerRunResult:
            calls["planner"] += 1
            return PlannerRunResult(
                success=False,
                error="Alibaba Qwen API key is invalid, lacks permission, or the model is not authorized.",
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_model_provider_stop", kind="full_agent"))
        with patch("agent.service.run_planner_agent", side_effect=unavailable_planner):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open Orders.",
                    initial_url="https://example.test",
                    platform_ephemeral=True,
                    closed_loop_required=True,
                ),
                job_id="job_model_provider_stop",
                case_id="case_model_provider_stop",
                instruction="Open Orders.",
            )

        self.assertFalse(item["final_success"])
        self.assertEqual(1, calls["planner"])
        self.assertEqual(1, item["closed_loop_rounds"])
        self.assertEqual("model_provider_unavailable", item["failure_category"])
        self.assertNotIn("closed_loop_stop_reason", item)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_platform_case_reuses_planner_confirmed_same_origin_asset_read_only(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Account login and choose government portal",
                instruction="Use account password login and choose the government portal.",
                initial_url="https://portal.example.test:60002/app-shell",
                end="Government portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Government Portal", "Workbench"]),
                action_dsl=_username_password_login_dsl(),
            )
        )
        asset_path = route_assets.asset_path_for(asset.asset_id)
        before = asset_path.read_bytes()
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(
                success=True,
                plan_markdown=(
                    "# Generator-Compatible Action Outline\n\n"
                    "- login_with_fields using TEST_USERNAME and TEST_PASSWORD\n"
                    "- click_text Government Portal\n"
                    "- click_text Open Orders"
                ),
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            captured["generator_verify_with_runner"] = kwargs.get("verify_with_runner")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('orders', async () => {});",
                action_dsl=_dsl("Open Orders"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_generated_code"] = kwargs.get("generated_code")
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_platform_same_origin", kind="platform_case"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Use account password login, choose Government Portal, and open Orders.",
                    initial_url="https://portal.example.test:60002",
                    platform_ephemeral=True,
                    generator_live_verify=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_platform_same_origin",
                case_id="case_platform_same_origin",
                instruction="Use account password login, choose Government Portal, and open Orders.",
            )

        self.assertTrue(item["final_success"])
        self.assertEqual("", captured["planner_setup_action_dsl"])
        self.assertIn("Government Portal", str(captured["generator_setup_action_dsl"]))
        self.assertIs(captured["generator_verify_with_runner"], True)
        self.assertEqual([asset.asset_id], item["route_asset_ids"])
        self.assertEqual("platform_same_origin_read_only_setup", item["reuse_role"])
        self.assertEqual(before, asset_path.read_bytes())

    def test_graph_bound_platform_case_uses_mcp_context_and_skips_similarity_assets(self) -> None:
        source = """// Agent platform self-contained bundle
const helperImplementationThatMustNotReachThePrompt = 'helper noise';
// <platform-case-body>
test('parent', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: '{{username}}',
    password: '{{password}}',
  });
  activePage = await clickTextAndMaybeSwitchPage(activePage, 'Government Portal');
  await expectPageOrPanelContains(activePage, 'Government Portal');
});
"""
        generation_context = PlatformGenerationContext(
            target_platform_case_id="case-graph-target",
            target_case_in_graph=True,
            project_case_graph_updated_at="2026-08-03T08:00:00.000Z",
            direct_parent_case_versions=[
                PlatformDirectParentCaseVersion(
                    platform_case_id="case-graph-parent",
                    platform_case_version_id="case-graph-parent-v4",
                    version_number=4,
                    name="登录政务门户",
                    description="登录并进入政务门户",
                    source_content=source,
                    source_content_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
                )
            ],
        )
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_generation_context"] = kwargs.get("generation_context")
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(
                success=True,
                plan_markdown="# Generator-Compatible Action Outline\n- 打开办酒场所",
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_generation_context"] = kwargs.get("generation_context")
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code(
                    "graph-bound case",
                    "办酒场所",
                    "登录后进入政务门户并打开办酒场所。",
                ),
                action_dsl=_dsl("办酒场所"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_graph_context", kind="platform_case"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch.object(
                service,
                "_select_route_asset_flow",
                side_effect=AssertionError("graph-bound cases must not use similarity assets"),
            ),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="登录后进入政务门户并打开办酒场所。",
                    initial_url="https://portal.example.test",
                    platform_case_id="case-graph-target",
                    platform_ephemeral=True,
                    generator_live_verify=False,
                    generation_context=generation_context,
                ),
                job_id="job_graph_context",
                case_id="case_graph_context",
                instruction="登录后进入政务门户并打开办酒场所。",
            )

        self.assertTrue(item["final_success"])
        self.assertEqual([], item["route_asset_ids"])
        self.assertIn("login_with_fields", str(captured["planner_setup_action_dsl"]))
        self.assertIn("Government Portal", str(captured["planner_setup_action_dsl"]))
        self.assertEqual(captured["planner_setup_action_dsl"], captured["generator_setup_action_dsl"])
        self.assertIn("case-graph-parent-v4", str(captured["planner_generation_context"]))
        self.assertIn("case-graph-parent-v4", str(captured["generator_generation_context"]))
        self.assertNotIn("helperImplementationThatMustNotReachThePrompt", str(captured["planner_generation_context"]))
        self.assertNotIn("helperImplementationThatMustNotReachThePrompt", str(captured["generator_generation_context"]))
        self.assertIn("Government Portal", str(captured["generator_generation_context"]))
        self.assertEqual("platform_direct_parent_executable_setup", item["reuse_role"])
        self.assertEqual("case-graph-parent-v4", item["platform_parent_setup_version_id"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_platform_case_rejects_post_login_tail_when_planner_requires_authentication(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Phone login and choose government portal",
                instruction="Use phone SMS login and choose the government portal.",
                initial_url="https://portal.example.test:60002/app-shell",
                end="Government portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["政务门户", "工作台"]),
                action_dsl=_phone_sms_login_dsl(),
            )
        )
        asset_path = route_assets.asset_path_for(asset.asset_id)
        before = asset_path.read_bytes()
        captured: dict[str, object] = {}
        generated_action_dsl = json.dumps(
            {
                "steps": [
                    {
                        "action": "login_with_fields",
                        "usernameEnv": "TEST_USERNAME",
                        "passwordEnv": "TEST_PASSWORD",
                    },
                    {"action": "click_text", "text": "政务门户"},
                    {"action": "click_text", "text": "统一订单"},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        )

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return PlannerRunResult(
                success=True,
                planner_live_observed=True,
                plan_markdown=(
                    "# Generator-Compatible Action Outline\n\n"
                    "- login_with_fields using TEST_USERNAME and TEST_PASSWORD\n"
                    "- click_text 政务门户\n"
                    "- click_text 统一订单"
                ),
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('orders', async () => {});",
                action_dsl=generated_action_dsl,
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_platform_reject_auth_tail", kind="platform_case"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction=(
                        "Use account password login, choose 政务门户, open 统一订单, "
                        "and view the details for serial 6."
                    ),
                    initial_url="https://portal.example.test:60002",
                    platform_ephemeral=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_platform_reject_auth_tail",
                case_id="case_platform_reject_auth_tail",
                instruction=(
                    "Use account password login, choose 政务门户, open 统一订单, "
                    "and view the details for serial 6."
                ),
            )

        final_plan = parse_action_plan_json(item["action_dsl"])
        job = service.get_job_status("job_platform_reject_auth_tail", include_large_artifacts=True)
        self.assertTrue(item["final_success"])
        self.assertEqual("", captured["planner_setup_action_dsl"])
        self.assertEqual("", captured["generator_setup_action_dsl"])
        self.assertEqual("login_with_fields", final_plan.steps[0].action)
        self.assertEqual([], item["route_asset_ids"])
        self.assertEqual("new_node", item["reuse_role"])
        self.assertEqual(
            "planner_auth_requires_complete_login_path",
            job.artifact_refs["route_asset_reuse_rejected_reason"],
        )
        self.assertEqual(before, asset_path.read_bytes())

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_planner_text_cannot_authorize_business_node_absent_from_original_goal(self) -> None:
        asset_url = "https://version-one.example.test:60002/tenant/#/workbench/index"
        portal = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Account login and choose government portal",
                instruction="Use account password login and choose the government portal.",
                initial_url=asset_url,
                end="Government portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Government Portal"]),
                action_dsl=_username_password_login_dsl(),
            )
        )
        information_service = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open Information Service",
                instruction="Open Information Service from the government portal.",
                initial_url=asset_url,
                depends_on_assets=[portal.asset_id],
                end="Information Service page",
                checkpoint=RouteCheckpoint(visible_texts=["Information Service"]),
                action_dsl=_dsl("Information Service"),
            )
        )
        agriculture = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open Agriculture Information Publishing list",
                instruction="Open Agriculture Information Publishing from Information Service.",
                initial_url=asset_url,
                depends_on_assets=[information_service.asset_id],
                end="Agriculture Information Publishing list",
                checkpoint=RouteCheckpoint(visible_texts=["Agriculture Information Publishing", "Sequence", "Title"]),
                action_dsl=_dsl("Agriculture Information Publishing", "Details"),
            )
        )
        original_goal = (
            "Use account password login, choose Government Portal, search Rural Tourism, "
            "open Unified Orders, and inspect row 6 Details."
        )
        planner_polluted_instruction = (
            original_goal
            + "\n\nPlanner observation: open Information Service and Agriculture Information Publishing."
        )

        service = AgentService(max_workers=1)
        matched_flow = service._select_route_asset_flow(
            instruction=planner_polluted_instruction,
            goal_instruction=original_goal,
            initial_url="https://version-one.example.test:60002",
            auth_instruction=original_goal,
            allow_same_origin=True,
            allow_incompatible_auth_tail=True,
        )
        provided_flow = service._select_route_asset_flow(
            instruction=planner_polluted_instruction,
            goal_instruction=original_goal,
            initial_url="https://version-one.example.test:60002",
            auth_instruction=original_goal,
            route_asset_ids=[agriculture.asset_id],
            allow_same_origin=True,
            allow_incompatible_auth_tail=True,
        )

        self.assertTrue(matched_flow)
        self.assertEqual([portal.asset_id], matched_flow["expanded_asset_ids"])
        self.assertNotIn("Agriculture Information Publishing", matched_flow["setup_action_dsl"])
        self.assertEqual({}, provided_flow)

    def test_full_agent_suite_pipeline_failure_blocks_items_without_marking_failed(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_failure",
                source_requirement="Open portal and then open terminal page.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal workbench.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal workbench",
                        checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                    ),
                    RouteFragment(
                        route_id="open_terminal",
                        title="Open terminal page",
                        instruction="From the portal workbench, open the terminal page.",
                        depends_on_route="open_portal",
                        end="Terminal page",
                        checkpoint=RouteCheckpoint(visible_texts=["Terminal"]),
                    ),
                ],
            )
        )

        async def fake_architect_agent(**kwargs: object) -> object:
            return type(
                "ArchitectResult",
                (),
                {
                    "success": True,
                    "summary": "suite",
                    "suite_id": suite.suite_id,
                    "suite": suite,
                    "raw_output": "",
                    "steps": [],
                    "error": None,
                    "model_dump": lambda self: {
                        "success": True,
                        "summary": "suite",
                        "suite_id": suite.suite_id,
                        "suite": suite.model_dump(),
                        "raw_output": "",
                        "steps": [],
                        "error": None,
                    },
                },
            )()

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Open terminal.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test';\ntest('tail', async () => {});",
                action_dsl=_dsl("Open Terminal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            return RunnerResult(
                success=False,
                summary="测试未通过：TimeoutError: locator.click: Timeout 10000ms exceeded.",
                error_context_texts=["waiting for getByRole('button', { name: '手机号登录' })"],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            return HealerRunResult(
                success=False,
                summary="No deterministic repair in this pipeline-failure test.",
                error="No repair candidate.",
            )

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_pipeline_failure",
                    instruction="Open portal and then open terminal page.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                    suite_pipeline_mode=True,
                    auto_recovery_max_cycles=1,
                    recovery_max_proposals_per_failure=1,
                )
            )
            service._futures[response.job_id].result(timeout=30)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertFalse(job.result["success"])
        self.assertEqual("suite_pipeline", job.result["execution_mode"])
        self.assertEqual(2, len(job.result["items"]))
        for item in job.result["items"]:
            self.assertIsNone(item["final_success"])
            self.assertIsNone(item["runner_success"])
            self.assertTrue(item["blocked_by_pipeline_failure"])
            self.assertIn("不会把这次流水线失败写成该执行项的独立失败", item["blocked_reason"])
            self.assertEqual({}, item["triage"])
        saved_suite = case_drafts.load_suite_by_id(suite.suite_id)
        self.assertIsNotNone(saved_suite)
        self.assertEqual(["generated", "generated"], [route.status for route in saved_suite.route_fragments])
        report = service.get_run_report(job_id=response.job_id).report_markdown
        self.assertIn("未执行（套件流水线失败，未单独执行）", report)
        self.assertIn("流水线自动失败归因", report)

    def test_full_agent_suite_pipeline_planner_failure_is_reported_at_top_level(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_planner_failure",
                source_requirement="Open portal and then open terminal page.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal workbench.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal workbench",
                        checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                    ),
                    RouteFragment(
                        route_id="open_terminal",
                        title="Open terminal page",
                        instruction="From the portal workbench, open the terminal page.",
                        depends_on_route="open_portal",
                        end="Terminal page",
                        checkpoint=RouteCheckpoint(visible_texts=["Terminal"]),
                    ),
                ],
            )
        )

        async def fake_architect_agent(**kwargs: object) -> object:
            return type(
                "ArchitectResult",
                (),
                {
                    "success": True,
                    "summary": "suite",
                    "suite_id": suite.suite_id,
                    "suite": suite,
                    "raw_output": "",
                    "steps": [],
                    "error": None,
                    "model_dump": lambda self: {
                        "success": True,
                        "summary": "suite",
                        "suite_id": suite.suite_id,
                        "suite": suite.model_dump(),
                        "raw_output": "",
                        "steps": [],
                        "error": None,
                    },
                },
            )()

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(success=False, plan_markdown="", error="planner setup blocked")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=AssertionError("Generator should not run")),
            patch("agent.service.run_runner_agent", side_effect=AssertionError("Runner should not run")),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_pipeline_planner_failure",
                    instruction="Open portal and then open terminal page.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                    suite_pipeline_mode=True,
                    allow_planner_recovery_fallback=False,
                )
            )
            service._futures[response.job_id].result(timeout=5)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertFalse(job.result["success"])
        self.assertEqual("Planner", job.result["failed_stage"])
        self.assertEqual("route", job.result["failed_item_kind"])
        self.assertEqual("open_portal", job.result["failed_item_id"])
        self.assertTrue(job.result["failure_reason"].startswith("planner setup blocked"))
        self.assertIn("解决建议：", job.result["failure_reason"])
        self.assertTrue(job.error.startswith("planner setup blocked"))
        self.assertIn("解决建议：", job.error)
        self.assertEqual("Planner", job.artifact_refs["failed_stage"])
        self.assertEqual("open_portal", job.artifact_refs["failed_item_id"])
        messages = [str(event.get("message") if isinstance(event, dict) else event.message) for event in job.events]
        levels = [str(event.get("level") if isinstance(event, dict) else event.level) for event in job.events]
        self.assertTrue(any("open_portal" in message and "planner setup blocked" in message for message in messages))
        self.assertIn("error", levels)
        failed_item = job.result["items"][0]
        self.assertEqual(0, failed_item["setup_action_dsl_step_count"])
        self.assertEqual(0, failed_item["pipeline_segment_action_dsl_step_count"])
        report = service.get_run_report(job_id=response.job_id).report_markdown
        self.assertIn("失败阶段：Planner", report)
        self.assertIn("失败执行项：route open_portal", report)
        self.assertIn("失败原因：planner setup blocked", report)

    def test_full_agent_planner_empty_result_is_reported_not_raised(self) -> None:
        async def fake_architect_agent(**kwargs: object) -> object:
            return type(
                "ArchitectResult",
                (),
                {
                    "success": True,
                    "summary": "no suite",
                    "suite_id": "",
                    "suite": None,
                    "raw_output": "",
                    "steps": [],
                    "error": None,
                    "model_dump": lambda self: {
                        "success": True,
                        "summary": "no suite",
                        "suite_id": "",
                        "suite": None,
                        "raw_output": "",
                        "steps": [],
                        "error": None,
                    },
                },
            )()

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(success=False, plan_markdown="", error="Unsupported LLM_PROVIDER 'openal-compatible http'.")

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=AssertionError("Generator should not run")),
            patch("agent.service.run_runner_agent", side_effect=AssertionError("Runner should not run")),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_planner_empty",
                    instruction="Verify terminal page.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                )
            )
            result = service._futures[response.job_id].result(timeout=5)

        job = service.get_job_status(response.job_id)
        self.assertEqual("completed", job.status)
        self.assertFalse(result["success"])
        self.assertEqual("Planner", result["items"][0]["failed_stage"])
        self.assertIn("Unsupported LLM_PROVIDER", result["items"][0]["failure_reason"])
        report = service.get_run_report(job_id=response.job_id).report_markdown
        self.assertIn("阶段失败：Planner", report)

    def test_update_draft_status_persists_generated_artifacts(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_draft_artifacts",
                source_requirement="Verify checkout.",
                initial_url="https://example.test",
                drafts=[
                    TestCaseDraft(
                        draft_id="draft_checkout",
                        title="Checkout",
                        instruction="Verify checkout.",
                        success_criteria=["Checkout page is visible."],
                    )
                ],
            )
        )

        updated = case_drafts.update_draft_status(
            suite_id=suite.suite_id,
            draft_id="draft_checkout",
            status="generated",
            plan_markdown="# Plan",
            action_dsl=_dsl("Checkout"),
            generated_code="import { test } from '@playwright/test';\ntest('x', async () => {});",
        )

        self.assertIsNotNone(updated)
        saved = case_drafts.load_suite_by_id(suite.suite_id)
        self.assertIsNotNone(saved)
        draft = saved.drafts[0]
        self.assertEqual("generated", draft.status)
        self.assertEqual("# Plan", draft.plan_markdown)
        self.assertIn("Checkout", draft.action_dsl)
        self.assertIn("@playwright/test", draft.generated_code)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_planner_can_disable_automatic_suite_route_asset_resolution(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_disable_auto_assets",
                source_requirement="Verify terminal business page.",
                initial_url="https://example.test",
                drafts=[
                    TestCaseDraft(
                        draft_id="draft_terminal",
                        title="Terminal business page",
                        instruction="Verify the terminal page after the portal is open.",
                        depends_on_assets=[asset.asset_id],
                        success_criteria=["The terminal page is visible."],
                    )
                ],
            )
        )
        captured: dict[str, object] = {}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured.update(kwargs)
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Verify terminal page.")

        service = AgentService(max_workers=1)
        with patch("agent.service.run_planner_agent", side_effect=fake_planner_agent):
            service.run_planner(
                PlannerRequest(
                    case_id="case_planner_no_assets",
                    suite_id=suite.suite_id,
                    suite_item_id="draft_terminal",
                    instruction="Verify the terminal page after the portal is open.",
                    initial_url="https://example.test",
                    explorer_enabled=True,
                    resolve_route_assets=False,
                )
            )

        self.assertEqual("", captured.get("setup_action_dsl"))
        self.assertEqual("", captured.get("prepared_case_context"))
        state = service.get_case_state("case_planner_no_assets")
        self.assertEqual([], state.route_asset_ids)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_records_healer_skip_reason_for_auth_environment_blocker(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            return RunnerResult(
                success=False,
                summary="Selected platform account is disabled.",
                stdout="Stored account password is corrupt or cannot be decrypted.",
                error_context_texts=["ProtectedSecretStorageError: missing WORKSPACE_SECRET_PROTECTION_KEY"],
            )
            return RunnerResult(
                success=False,
                summary="测试未通过：Error: expect(page).toHaveURL(expected) failed",
                stdout="登录 验证码 session expired",
                error_context_texts=["textbox 验证码; button 登录 disabled"],
            )

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(success=False, error="Planner recovery intentionally unavailable in this unit test.")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_full_auth_skip", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_healer_agent", side_effect=AssertionError("Healer should be skipped by environment blocker triage")),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_full_auth_skip",
                case_id="case_full_auth_skip",
                instruction="Open the portal workbench.",
                item_kind="direct_case",
                route_asset_ids=[asset.asset_id],
            )

        self.assertFalse(item["final_success"])
        self.assertFalse(item["healer_attempted"])
        self.assertIn("自动归因", item["healer_skip_reason"])
        self.assertEqual("auth_environment_blocker", item["triage"]["category"])
        self.assertTrue(item["triage"]["is_environment_blocker"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_classifies_evidence_screenshot_mime_failure_as_helper_gap(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="登录并选择门户",
                instruction="使用手机号登录系统，并选择政务门户。",
                initial_url="https://example.test",
                end="已进入政务门户",
                checkpoint=RouteCheckpoint(visible_texts=["政务门户"]),
                action_dsl=_dsl("政务门户"),
            )
        )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            return RunnerResult(
                success=False,
                summary='测试未通过：Error: path: unsupported mime type "null"',
                stdout='Error: path: unsupported mime type "null"\n at tests\\helpers\\evidence.ts:9\n page.screenshot',
                error_context_texts=["takeEvidenceScreenshot failed after 登录 route reached 政务门户"],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            return HealerRunResult(
                success=False,
                summary="Healer could not produce a repair in this deterministic test.",
                error="No model repair returned.",
            )

        service = AgentService(max_workers=1)
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_evidence_helper",
                source_requirement="登录并选择政务门户",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="login_and_select_portal",
                        title="登录并选择政务门户",
                        instruction="使用手机号登录系统，并选择政务门户。",
                        depends_on_assets=[asset.asset_id],
                        end="已进入政务门户",
                        checkpoint=RouteCheckpoint(visible_texts=["政务门户"]),
                    )
                ],
            )
        )
        save_job_state(JobState(job_id="job_full_evidence_helper_skip", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="使用手机号登录系统，并选择政务门户。",
                    initial_url="https://example.test",
                    auto_heal=True,
                    direct_reuse_min_score=1.1,
                ),
                job_id="job_full_evidence_helper_skip",
                case_id="case_full_evidence_helper_skip",
                instruction="使用手机号登录系统，并选择政务门户。",
                suite_id=suite.suite_id,
                item_id="login_and_select_portal",
                item_kind="route",
                route_asset_ids=[asset.asset_id],
            )

        self.assertFalse(item["final_success"])
        self.assertTrue(item["healer_attempted"])
        self.assertEqual("helper_gap", item["triage"]["category"])
        self.assertEqual("No model repair returned.", item["healer_skip_reason"])

        report_path = service._write_full_agent_report(
            job_id="job_full_auth_skip",
            result={
                "case_id": "case_full_auth_skip",
                "suite_id": "",
                "success": False,
                "summary": "全自动流程完成 0/1 个执行项。",
                "items": [item],
            },
        )
        report = report_path.read_text(encoding="utf-8")
        self.assertIn("# 全自动 Agent 执行报告", report)
        self.assertIn("Healer：已运行", report)
        self.assertIn("自动失败归因", report)

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_reruns_generator_when_click_timeout_triage_requests_it(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open ticketing",
                instruction="Open ticketing page and choose scenic spot.",
                initial_url="https://example.test",
                end="Ticketing page",
                checkpoint=RouteCheckpoint(visible_texts=["Ticketing"]),
                action_dsl=_dsl("Ticketing", "Scenic spot"),
            )
        )
        captured: dict[str, object] = {
            "runner_codes": [],
            "generator_verify_with_runner": None,
            "generator_setup_action_dsl": None,
        }

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            runner_codes = captured["runner_codes"]
            assert isinstance(runner_codes, list)
            runner_codes.append(str(kwargs.get("generated_code") or ""))
            if len(runner_codes) == 1:
                return RunnerResult(
                    success=False,
                    summary="测试未通过：TimeoutError: locator.click: Timeout 10000ms exceeded.",
                    error="测试未通过：TimeoutError: locator.click: Timeout 10000ms exceeded.",
                    error_context_texts=[
                        "TimeoutError: locator.click: Timeout 10000ms exceeded.\n"
                        "Call log:\n"
                        "  - waiting for getByRole('button', { name: '景点', exact: true })\n"
                        "   at ..\\helpers\\interaction.ts:176\n"
                        "   at clickTextAndMaybeSwitchPage (M:\\Desktop\\3.0\\tests\\helpers\\interaction.ts:176:20)"
                    ],
                )
            return RunnerResult(success=True, summary="PASS")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_verify_with_runner"] = kwargs.get("verify_with_runner")
            captured["generator_setup_action_dsl"] = kwargs.get("setup_action_dsl")
            return GeneratedTestResult(
                success=True,
                summary="Generator recovered dropdown action.",
                code="import { test } from '@playwright/test';\ntest('recovered', async () => {});",
                action_dsl='{"steps":[{"action":"select_option","label":"景点","option":"花海世界"}]}',
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_full_generator_retry", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch(
                "agent.service.run_healer_agent",
                side_effect=AssertionError("Healer should not run after Generator recovery succeeds"),
            ),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open ticketing page and choose scenic spot.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_full_generator_retry",
                case_id="case_full_generator_retry",
                instruction="Open ticketing page and choose scenic spot.",
                item_kind="direct_case",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertTrue(item["generator_retry_attempted"])
        self.assertTrue(item["generator_retry_success"])
        self.assertFalse(item["healer_attempted"])
        self.assertEqual("regenerate_candidate_from_latest_failure", item["triage"]["recommended_action"])
        self.assertIs(captured["generator_verify_with_runner"], True)
        runner_codes = captured["runner_codes"]
        self.assertIsInstance(runner_codes, list)
        self.assertEqual(2, len(runner_codes))
        self.assertIn("selectOptionByLabel", str(runner_codes[-1]))
        self.assertIn('label: "景点"', str(runner_codes[-1]))
        self.assertIn('option: "花海世界"', str(runner_codes[-1]))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_reruns_planner_then_generator_for_observation_gap(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open orders",
                instruction="Open the orders page.",
                initial_url="https://example.test",
                end="Orders page",
                checkpoint=RouteCheckpoint(visible_texts=["Orders"]),
                action_dsl=_dsl("Orders"),
            )
        )
        captured: dict[str, object] = {
            "runner_codes": [],
            "planner_revision_feedback": "",
            "generator_approved_plan": "",
            "generator_verify_with_runner": None,
        }

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            runner_codes = captured["runner_codes"]
            assert isinstance(runner_codes, list)
            runner_codes.append(str(kwargs.get("generated_code") or ""))
            if len(runner_codes) == 1:
                return RunnerResult(
                    success=False,
                    summary="Error: text not found on the current page.",
                    error="Error: text not found on the current page.",
                    error_context_texts=[
                        "waiting for getByText('Orders')\nlocator resolved to 0 elements"
                    ],
                )
            return RunnerResult(success=True, summary="PASS")

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_revision_feedback"] = str(kwargs.get("revision_feedback") or "")
            return PlannerRunResult(
                success=True,
                plan_markdown="# New Plan\n\n- Open the unified orders page from the observed navigation.",
                steps=["Observed the live navigation and found the orders entry."],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_approved_plan"] = str(kwargs.get("approved_plan") or "")
            captured["generator_verify_with_runner"] = kwargs.get("verify_with_runner")
            return GeneratedTestResult(
                success=True,
                summary="Generator regenerated from Planner retry.",
                code="import { test } from '@playwright/test';\ntest('planner recovered', async () => {});",
                action_dsl='{"steps":[{"action":"click_text","text":"Unified Orders"}]}',
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_full_planner_retry", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch(
                "agent.service.run_healer_agent",
                side_effect=AssertionError("Healer should not run after Planner/Generator recovery succeeds"),
            ),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open the orders page.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_full_planner_retry",
                case_id="case_full_planner_retry",
                instruction="Open the orders page.",
                item_kind="direct_case",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertTrue(item["planner_retry_attempted"])
        self.assertTrue(item["planner_retry_success"])
        self.assertTrue(item["generator_retry_attempted"])
        self.assertTrue(item["generator_retry_success"])
        self.assertFalse(item["healer_attempted"])
        self.assertEqual("planner_observation_gap", item["triage"]["category"])
        self.assertEqual("refresh_planner_observation", item["triage"]["recommended_action"])
        self.assertIn("runner triage recommended", str(captured["planner_revision_feedback"]).lower())
        self.assertIn("# New Plan", str(captured["generator_approved_plan"]))
        self.assertIs(captured["generator_verify_with_runner"], True)
        runner_codes = captured["runner_codes"]
        self.assertIsInstance(runner_codes, list)
        self.assertEqual(2, len(runner_codes))
        self.assertIn("Unified Orders", str(runner_codes[-1]))

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_full_agent_reexplores_again_for_a_new_code_version_before_stopping(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open product",
                instruction="Open the requested product.",
                initial_url="https://example.test",
                end="Product page",
                checkpoint=RouteCheckpoint(visible_texts=["Product"]),
                action_dsl=_dsl("Product"),
            )
        )
        captured: dict[str, list[str]] = {"runner_codes": [], "planner_feedback": [], "generator_plans": []}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            runner_codes = captured["runner_codes"]
            runner_codes.append(str(kwargs.get("generated_code") or ""))
            if len(runner_codes) < 3:
                return RunnerResult(
                    success=False,
                    summary="Error: No visible candidate locator found",
                    error="Error: No visible candidate locator found",
                    error_context_texts=[
                        "Error: No visible candidate locator found\n"
                        "Page snapshot shows a search textbox and the requested product entry."
                    ],
                )
            return RunnerResult(success=True, summary="PASS")

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_feedback"].append(str(kwargs.get("revision_feedback") or ""))
            return PlannerRunResult(
                success=True,
                plan_markdown=f"# Reexplored plan {len(captured['planner_feedback'])}\n\n- Click the visible product entry.",
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            generated_plans = captured["generator_plans"]
            generated_plans.append(str(kwargs.get("approved_plan") or ""))
            attempt = len(generated_plans)
            return GeneratedTestResult(
                success=True,
                summary=f"Generator recovery {attempt}.",
                code=_executable_mock_code(
                    f"recovered-{attempt}",
                    f"Product {attempt}",
                    "Open the requested product.",
                ),
                action_dsl=_dsl(f"Product {attempt}"),
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_multi_reexplore", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_healer_agent", side_effect=AssertionError("Healer should not run for a planner observation gap")),
        ):
            item = service._run_full_agent_item(
                request=FullAgentRunRequest(
                    instruction="Open the requested product.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=3,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_multi_reexplore",
                case_id="case_multi_reexplore",
                instruction="Open the requested product.",
                item_kind="direct_case",
                route_asset_ids=[asset.asset_id],
            )

        self.assertTrue(item["final_success"])
        self.assertEqual(3, len(captured["runner_codes"]))
        self.assertEqual(2, len(captured["planner_feedback"]))
        self.assertEqual(2, len(captured["generator_plans"]))
        self.assertTrue(item["auto_recovery_attempts"])
        self.assertIn("Auto recovery cycle 2", captured["planner_feedback"][-1])

    def test_full_agent_does_not_chain_healer_after_planner_owned_recovery(self) -> None:
        captured: dict[str, object] = {"runner": 0, "planner": 0, "generator": 0, "healer": 0}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] = int(captured["runner"]) + 1
            generated_code = str(kwargs.get("generated_code") or "")
            if "healed" in generated_code:
                return RunnerResult(success=True, summary="PASS")
            return RunnerResult(
                success=False,
                summary="Error: No visible candidate locator found",
                error="Error: No visible candidate locator found",
                error_context_texts=["Page snapshot shows a different live page state."],
            )

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner"] = int(captured["planner"]) + 1
            return PlannerRunResult(success=True, plan_markdown="# Re-explored plan\n\n- Use the visible target.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator"] = int(captured["generator"]) + 1
            attempt = int(captured["generator"])
            return GeneratedTestResult(
                success=True,
                summary="Generated a new candidate.",
                code=_executable_mock_code(
                    f"candidate-{attempt}",
                    f"Candidate {attempt}",
                    "Open the requested product.",
                ),
                action_dsl=_dsl("Open the requested product."),
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            captured["healer"] = int(captured["healer"]) + 1
            return HealerRunResult(
                success=True,
                summary="Healer produced a complete repair.",
                healed_code=_executable_mock_code(
                    "healed",
                    "healed",
                    "Open the requested product.",
                ),
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_observation_healer_fallback", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Open the requested product.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=2,
                ),
                job_id="job_observation_healer_fallback",
                case_id="case_observation_healer_fallback",
                instruction="Open the requested product.",
                generated_code="old generated code",
                plan_markdown="# Original plan",
                action_dsl=_dsl("Original target"),
            )

        self.assertFalse(result["success"])
        self.assertFalse(result["healer_attempted"])
        self.assertEqual(0, captured["healer"])
        self.assertEqual(2, captured["runner"])
        self.assertEqual(1, captured["planner"])
        self.assertEqual(1, captured["generator"])
        self.assertIn("Open the requested product.", result["final_generated_code"])
        self.assertEqual("action_dsl", result["final_code_origin"])
        self.assertFalse(result["final_code_verified"])
        final_state = service.get_case_state("case_observation_healer_fallback")
        self.assertIn("Open the requested product.", final_state.generated_code)
        self.assertEqual("action_dsl", final_state.generated_code_origin)

    def test_full_agent_rejects_same_healer_candidate_before_second_runner(self) -> None:
        captured = {"runner": 0, "generator": 0, "healer": 0}
        failed_code = _executable_mock_code(
            "same candidate",
            "Buy",
            "Click Buy and verify completion.",
        )
        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] += 1
            return RunnerResult(
                success=False,
                summary="TimeoutError: locator.click: Timeout 10000ms exceeded.",
                error="TimeoutError: locator.click: Timeout 10000ms exceeded.",
                error_context_texts=["waiting for getByRole('button', { name: 'Buy' })"],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator"] += 1
            return GeneratedTestResult(
                success=True,
                summary="Generator returned the same candidate.",
                code=failed_code,
                action_dsl=_dsl("Buy"),
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            captured["healer"] += 1
            current_candidate = str(kwargs.get("generated_code") or "")
            return HealerRunResult(
                success=True,
                summary="Healer returned the unchanged candidate.",
                healed_code=current_candidate,
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_same_candidate_healer", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Click Buy and verify completion.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=2,
                ),
                job_id="job_same_candidate_healer",
                case_id="case_same_candidate_healer",
                instruction="Click Buy and verify completion.",
                generated_code=failed_code,
                plan_markdown="# Plan\n\n- Click Buy.",
                action_dsl=_dsl("Buy"),
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["healer_attempted"])
        self.assertEqual("action_dsl", result["final_code_origin"])
        self.assertEqual(1, captured["runner"])
        self.assertEqual(0, captured["generator"])
        self.assertEqual(2, captured["healer"])
        self.assertEqual(1, result["runner_candidate_count"])
        self.assertEqual(2, len(result["proposal_rejections"]))
        self.assertTrue(all(not item["runner_consumed"] for item in result["proposal_rejections"]))
        self.assertIn("same unusable output", result["auto_recovery_stop_reason"])

    def test_full_agent_escalates_healer_layer_after_same_failure_fingerprint(self) -> None:
        captured: dict[str, object] = {"runner": 0, "healer_history": []}
        initial_code = _executable_mock_code(
            "initial locator strategy",
            "Requested record",
            "Open the requested record.",
        )
        first_repair = _executable_mock_code(
            "role locator repair",
            "Role-based target",
            "Open the requested record.",
        )
        second_repair = _executable_mock_code(
            "page-state repair",
            "Stable page state",
            "Open the requested record.",
        )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] = int(captured["runner"]) + 1
            if str(kwargs.get("generated_code") or "") == second_repair:
                return RunnerResult(success=True, summary="PASS")
            return RunnerResult(
                success=False,
                summary="No candidate matched the semantic target.",
                error="No candidate matched the semantic target.",
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="LOCATOR_NOT_FOUND",
                        failure_stage="click_table_row_action_button",
                        message="No candidate matched the semantic target.",
                        current_url="https://example.test/records",
                        page_title="Records",
                    )
                ],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            histories = captured["healer_history"]
            assert isinstance(histories, list)
            healing_input = kwargs.get("healing_input") or {}
            assert isinstance(healing_input, dict)
            histories.append(list(healing_input.get("repairHistory") or []))
            if len(histories) == 1:
                return HealerRunResult(
                    success=True,
                    summary="Changed the locator strategy.",
                    healed_code=first_repair,
                    repair_layer="locator",
                )
            return HealerRunResult(
                success=True,
                summary="Escalated to page-state recovery.",
                healed_code=second_repair,
                repair_layer="interaction",
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_healer_layer_escalation", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
            patch("agent.service.run_generator_agent", side_effect=AssertionError("Locator diagnostics belong to Healer.")),
            patch("agent.service.run_planner_agent", side_effect=AssertionError("Locator diagnostics do not require route re-exploration.")),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Open the requested record.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=3,
                ),
                job_id="job_healer_layer_escalation",
                case_id="case_healer_layer_escalation",
                instruction="Open the requested record.",
                generated_code=initial_code,
                plan_markdown="# Plan\n\n- Open the requested record.",
                action_dsl=_dsl("Requested record"),
            )

        self.assertTrue(result["success"])
        self.assertEqual(3, captured["runner"])
        histories = captured["healer_history"]
        self.assertEqual(2, len(histories))  # type: ignore[arg-type]
        self.assertEqual([], histories[0])  # type: ignore[index]
        self.assertEqual("locator", histories[1][0]["strategy"])  # type: ignore[index]
        self.assertEqual(second_repair, result["final_generated_code"])
        self.assertEqual("healer", result["final_code_origin"])
        self.assertTrue(result["final_code_verified"])

    def test_full_agent_rejects_exact_healer_candidate_without_retrying_same_owner(self) -> None:
        initial_code = _executable_mock_code("initial equivalent strategy", "Requested record")
        repaired_code = _executable_mock_code("different executable strategy", "Stable record page")
        captured: dict[str, object] = {"runner": 0, "healer_inputs": []}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] = int(captured["runner"]) + 1
            if str(kwargs.get("generated_code") or "") == repaired_code:
                return RunnerResult(success=True, summary="PASS")
            return RunnerResult(
                success=False,
                summary="No candidate matched the semantic target.",
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="LOCATOR_NOT_FOUND",
                        failure_stage="click_table_row_action_button",
                        message="No candidate matched the semantic target.",
                        current_url="https://example.test/records",
                    )
                ],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            healer_inputs = captured["healer_inputs"]
            assert isinstance(healer_inputs, list)
            healing_input = kwargs.get("healing_input") or {}
            assert isinstance(healing_input, dict)
            healer_inputs.append(healing_input)
            if len(healer_inputs) == 1:
                return HealerRunResult(
                    success=True,
                    summary="Accidentally returned the existing candidate.",
                    healed_code=initial_code,
                    repair_layer="locator",
                )
            return HealerRunResult(
                success=True,
                summary="Switched to a different executable target strategy.",
                healed_code=repaired_code,
                repair_layer="interaction",
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_equivalent_healer_switch", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Open the requested record.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=2,
                ),
                job_id="job_equivalent_healer_switch",
                case_id="case_equivalent_healer_switch",
                instruction="Open the requested record.",
                generated_code=initial_code,
                plan_markdown="# Plan\n\n- Open the requested record.",
                action_dsl=_dsl("Requested record"),
            )

        self.assertTrue(result["success"])
        self.assertEqual(2, captured["runner"])
        healer_inputs = captured["healer_inputs"]
        self.assertEqual(2, len(healer_inputs))  # type: ignore[arg-type]
        self.assertEqual(1, len(result["repair_history"]))
        self.assertEqual(1, len(result["proposal_rejections"]))
        self.assertEqual(2, result["runner_candidate_count"])
        self.assertEqual(repaired_code, result["final_generated_code"])
        self.assertTrue(result["final_code_verified"])

    def test_full_agent_stops_when_selected_healer_produces_no_candidate(self) -> None:
        initial_code = _executable_mock_code("initial no-code strategy", "Requested record")
        repaired_code = _executable_mock_code("recovered after no-code", "Stable record page")
        captured: dict[str, object] = {"runner": 0, "healer": 0, "second_history": []}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] = int(captured["runner"]) + 1
            if str(kwargs.get("generated_code") or "") == repaired_code:
                return RunnerResult(success=True, summary="PASS")
            return RunnerResult(
                success=False,
                summary="No candidate matched the semantic target.",
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="LOCATOR_NOT_FOUND",
                        failure_stage="click_table_row_action_button",
                        message="No candidate matched the semantic target.",
                        current_url="https://example.test/records",
                    )
                ],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            captured["healer"] = int(captured["healer"]) + 1
            if int(captured["healer"]) == 1:
                return HealerRunResult(
                    success=False,
                    summary="Structured response was incomplete.",
                    error="No executable repair candidate was produced.",
                )
            healing_input = kwargs.get("healing_input") or {}
            assert isinstance(healing_input, dict)
            captured["second_history"] = list(healing_input.get("repairHistory") or [])
            return HealerRunResult(
                success=True,
                summary="Recovered with a complete candidate.",
                healed_code=repaired_code,
                repair_layer="interaction",
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_healer_no_code_retry", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Open the requested record.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=2,
                ),
                job_id="job_healer_no_code_retry",
                case_id="case_healer_no_code_retry",
                instruction="Open the requested record.",
                generated_code=initial_code,
                plan_markdown="# Plan\n\n- Open the requested record.",
                action_dsl=_dsl("Requested record"),
            )

        self.assertTrue(result["success"])
        self.assertEqual(2, captured["runner"])
        self.assertEqual(2, captured["healer"])
        second_history = captured["second_history"]
        self.assertEqual(0, len(second_history))  # type: ignore[arg-type]
        self.assertEqual(1, len(result["repair_history"])
        )
        self.assertEqual(1, len(result["proposal_rejections"]))
        self.assertEqual(repaired_code, result["final_generated_code"])
        self.assertTrue(result["final_code_verified"])

    def test_execution_context_empty_healer_output_stops_after_direct_rebuild_attempt(self) -> None:
        initial_code = _executable_mock_code("initial auth guard", "Requested workbench")
        captured = {"runner": 0, "healer": 0}

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] += 1
            return RunnerResult(
                success=False,
                summary="Authentication state was not ready.",
                steps=[
                    'Runner structured failure: {"failure_type":"AUTH_STATE_NOT_READY",'
                    '"failure_stage":"execution_context_guard:menu"}'
                ],
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="AUTH_STATE_NOT_READY",
                        failure_stage="execution_context_guard:menu",
                        message="Login submit remained in a loading state.",
                    )
                ],
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            captured["healer"] += 1
            return HealerRunResult(
                success=False,
                summary="No complete candidate was produced.",
                error="No executable repair candidate was produced.",
            )

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_empty_execution_context_healer", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Restore authentication and open the requested workbench.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=10,
                ),
                job_id="job_empty_execution_context_healer",
                case_id="case_empty_execution_context_healer",
                instruction="Restore authentication and open the requested workbench.",
                generated_code=initial_code,
                plan_markdown="# Plan\n\n- Open the requested workbench.",
                action_dsl=_dsl("Requested workbench"),
            )

        self.assertFalse(result["success"])
        self.assertEqual(1, captured["runner"])
        self.assertEqual(2, captured["healer"])
        self.assertEqual(2, len(result["proposal_rejections"]))
        self.assertIn("repair_wait_and_state_transition", result["proposal_attempts"][0]["strategy"])
        self.assertIn("regenerate_failed_action_from_evidence", result["proposal_attempts"][1]["strategy"])
        self.assertIn("same unusable output", result["auto_recovery_stop_reason"])

    def test_full_agent_keeps_click_timeout_with_single_healer_owner(self) -> None:
        captured: dict[str, object] = {
            "runner_codes": [],
            "generator_plans": [],
            "healer_codes": [],
        }
        initial_code = _executable_mock_code(
            "initial",
            "Continue",
            "Click Continue.",
        )
        healed_code = _executable_mock_code(
            "healed-fails",
            "healed-fails",
            "Click Continue.",
        )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            runner_codes = captured["runner_codes"]
            assert isinstance(runner_codes, list)
            runner_codes.append(str(kwargs.get("generated_code") or ""))
            if len(runner_codes) == 3:
                return RunnerResult(success=True, summary="PASS")
            return RunnerResult(
                success=False,
                summary="TimeoutError: locator.click: Timeout 10000ms exceeded.",
                error="TimeoutError: locator.click: Timeout 10000ms exceeded.",
                error_context_texts=["waiting for getByRole('button', { name: 'Continue' })"],
            )

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            generator_plans = captured["generator_plans"]
            assert isinstance(generator_plans, list)
            generator_plans.append(str(kwargs.get("approved_plan") or ""))
            return GeneratedTestResult(
                success=True,
                summary="Generator recovered after Healer failure.",
                code=_executable_mock_code(
                    "generator-after-healer",
                    "Continue",
                    "Click Continue.",
                ),
                action_dsl=_dsl("Continue"),
            )

        async def fake_healer_agent(**kwargs: object) -> HealerRunResult:
            healer_codes = captured["healer_codes"]
            assert isinstance(healer_codes, list)
            healer_codes.append(str(kwargs.get("generated_code") or ""))
            return HealerRunResult(success=True, summary="Healer candidate.", healed_code=healed_code)

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_healer_then_generator", kind="full_agent"))
        with (
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_healer_agent", side_effect=fake_healer_agent),
        ):
            result = service._run_full_agent_runner_with_heal(
                request=FullAgentRunRequest(
                    instruction="Click Continue.",
                    initial_url="https://example.test",
                    auto_heal=True,
                    auto_recovery_max_cycles=3,
                ),
                job_id="job_healer_then_generator",
                case_id="case_healer_then_generator",
                instruction="Click Continue.",
                generated_code=initial_code,
                plan_markdown="# Plan\n\n- Click Continue.",
                action_dsl=_dsl("Continue"),
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["healer_attempted"])
        runner_codes = captured["runner_codes"]
        self.assertEqual(2, len(runner_codes))  # type: ignore[arg-type]
        self.assertIn("healed-fails", runner_codes[1])  # type: ignore[index]
        self.assertIn("healed-fails", result["final_generated_code"])
        self.assertEqual("healer", result["final_code_origin"])
        self.assertEqual(0, len(captured["generator_plans"]))  # type: ignore[arg-type]
        self.assertGreater(len(captured["healer_codes"]), 2)  # type: ignore[arg-type]
        self.assertEqual(2, result["runner_candidate_count"])
        self.assertGreaterEqual(len(result["proposal_rejections"]), 1)
        self.assertIn("same unusable output", result["auto_recovery_stop_reason"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_suite_pipeline_delivers_the_healer_code_that_runner_verified(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal.",
                initial_url="https://example.test",
                end="Portal",
                checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_healed_delivery",
                source_requirement="Open the portal.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal",
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                        status="approved",
                    )
                ],
            )
        )
        healed_code = "import { test } from '@playwright/test';\ntest('healed-pipeline', async () => {});"
        failed_runner = RunnerResult(success=False, summary="initial failure")
        passed_runner = RunnerResult(success=True, summary="PASS")
        bundle = {
            "runner": failed_runner,
            "healer": HealerRunResult(success=True, healed_code=healed_code),
            "rerun": passed_runner,
            "final_runner": passed_runner,
            "triage": None,
            "healer_attempted": True,
            "healer_skip_reason": "",
            "planner_retry_attempted": False,
            "planner_retry_success": None,
            "planner_retry_summary": "",
            "planner_retry_error": "",
            "generator_retry_attempted": False,
            "generator_retry_success": None,
            "generator_retry_summary": "",
            "generator_retry_error": "",
            "auto_recovery_attempts": [],
            "auto_recovery_stop_reason": "",
            "final_plan_markdown": "# Verified plan",
            "final_action_dsl": _dsl("Open Portal"),
            "final_generated_code": healed_code,
            "final_code_origin": "healer",
            "final_code_verified": True,
            "success": True,
        }

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_healed_delivery", kind="full_agent"))
        with patch.object(service, "_run_full_agent_runner_with_heal", return_value=bundle):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_healed_delivery",
                suite=suite,
                requested_case_id="case_healed_delivery",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual(healed_code, result["pipeline_generated_code"])
        self.assertEqual("healer", result["pipeline_generated_code_origin"])
        self.assertTrue(result["pipeline_code_verified"])

        run_dir = Path(self.tempdir.name) / "delivery"
        run_dir.mkdir(parents=True, exist_ok=True)
        refs = service._write_full_agent_chain_artifacts(
            job_id="job_healed_delivery",
            result=result,
            run_dir=run_dir,
        )
        delivered_path = Path(refs["final_generated_code_path"])
        self.assertEqual(healed_code, delivered_path.read_text(encoding="utf-8"))
        self.assertEqual([str(delivered_path)], refs["verified_playwright_code_paths"])

    @unittest.skip("Legacy Agent-owned route-asset contract was removed; platform generation_context is authoritative.")
    def test_suite_pipeline_preserves_healer_attempt_on_final_failure(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal.",
                initial_url="https://example.test",
                end="Portal",
                checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_healer_failure_visible",
                source_requirement="Open the portal.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal",
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                        status="approved",
                    )
                ],
            )
        )
        failed_runner = RunnerResult(success=False, summary="Runner failed after Healer.")
        bundle = {
            "runner": failed_runner,
            "healer": HealerRunResult(success=False, error="No executable repair."),
            "rerun": None,
            "final_runner": failed_runner,
            "triage": None,
            "healer_attempted": True,
            "healer_skip_reason": "No executable repair.",
            "planner_retry_attempted": False,
            "planner_retry_success": None,
            "planner_retry_summary": "",
            "planner_retry_error": "",
            "generator_retry_attempted": False,
            "generator_retry_success": None,
            "generator_retry_summary": "",
            "generator_retry_error": "",
            "auto_recovery_attempts": [],
            "auto_recovery_stop_reason": "No executable repair.",
            "final_plan_markdown": "# Plan",
            "final_action_dsl": _dsl("Open Portal"),
            "final_generated_code": "import { test } from '@playwright/test';\ntest('failed', async () => {});",
            "final_code_origin": "healer",
            "final_code_verified": False,
            "success": False,
        }

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_healer_failure_visible", kind="full_agent"))
        with patch.object(service, "_run_full_agent_runner_with_heal", return_value=bundle):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction=suite.source_requirement,
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    direct_reuse_min_score=0.5,
                ),
                job_id="job_healer_failure_visible",
                suite=suite,
                requested_case_id="case_healer_failure_visible",
                architect_success=True,
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["items"][0]["healer_attempted"])
        self.assertFalse(result["items"][0]["healer_success"])
        self.assertIn("No executable repair", result["items"][0]["healer_skip_reason"])

    def test_item_runner_writes_each_verified_final_code_as_an_mcp_artifact(self) -> None:
        code = "import { test } from '@playwright/test';\ntest('verified-item', async () => {});"
        result = {
            "case_id": "case_verified_item",
            "instruction": "Verify item.",
            "suite_id": "",
            "success": True,
            "execution_mode": "item_runner",
            "items": [
                {
                    "kind": "case",
                    "item_id": "",
                    "case_id": "case_verified_item",
                    "instruction": "Verify item.",
                    "final_success": True,
                    "final_code_verified": True,
                    "final_code_origin": "healer",
                    "generated_code": code,
                    "action_dsl": _dsl("Verified Item"),
                }
            ],
        }
        service = AgentService(max_workers=1)
        run_dir = Path(self.tempdir.name) / "item_delivery"
        run_dir.mkdir(parents=True, exist_ok=True)

        refs = service._write_full_agent_chain_artifacts(
            job_id="job_verified_item",
            result=result,
            run_dir=run_dir,
        )

        delivered_path = Path(refs["final_generated_code_path"])
        self.assertEqual(code + "\n", delivered_path.read_text(encoding="utf-8"))
        self.assertEqual([str(delivered_path)], refs["verified_playwright_code_paths"])
        self.assertEqual(str(delivered_path), result["items"][0]["final_generated_code_path"])

    def test_suite_pipeline_falls_back_to_independent_auto_items_when_planner_stage_fails(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_pipeline_stage_fallback",
                source_requirement="Open the portal.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="route_portal",
                        title="Open portal",
                        instruction="Open the portal.",
                        checkpoint=RouteCheckpoint(visible_texts=["Portal"]),
                        status="approved",
                    )
                ],
            )
        )
        captured: dict[str, int] = {"planner": 0, "generator": 0, "runner": 0}

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner"] += 1
            if captured["planner"] == 1:
                return PlannerRunResult(success=False, error="Planner returned no plan.")
            return PlannerRunResult(success=True, plan_markdown="# Plan\n\n- Open the portal.")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator"] += 1
            return GeneratedTestResult(
                success=True,
                code=_executable_mock_code("pipeline fallback portal", "Open Portal"),
                action_dsl=_dsl("Open Portal"),
            )

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner"] += 1
            return RunnerResult(success=True, summary="PASS")

        service = AgentService(max_workers=1)
        save_job_state(JobState(job_id="job_pipeline_stage_fallback", kind="full_agent"))
        with (
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            result = service._run_full_agent_suite_pipeline(
                request=FullAgentRunRequest(
                    instruction="Open the portal.",
                    initial_url="https://example.test",
                    suite_pipeline_mode=True,
                    auto_heal=True,
                ),
                job_id="job_pipeline_stage_fallback",
                suite=suite,
                requested_case_id="case_pipeline_stage_fallback",
                architect_success=True,
            )

        self.assertTrue(result["success"])
        self.assertEqual("item_runner_fallback", result["execution_mode"])
        self.assertEqual(1, captured["generator"])
        self.assertEqual(1, captured["runner"])
        self.assertIn("pipeline", str(result["pipeline_fallback_reason"]).lower())

    def test_update_suite_items_edits_adds_deletes_and_approves(self) -> None:
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_review_edit",
                source_requirement="Review split.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="route_keep",
                        title="Old route",
                        instruction="Open the old route.",
                        checkpoint=RouteCheckpoint(visible_texts=["Old"]),
                        plan_markdown="# Existing Plan",
                        action_dsl=_dsl("Old"),
                        generated_code="import { test } from '@playwright/test';\ntest('old', async () => {});",
                        status="generated",
                    ),
                    RouteFragment(
                        route_id="route_delete",
                        title="Delete route",
                        instruction="Delete this route.",
                    ),
                ],
                drafts=[
                    TestCaseDraft(
                        draft_id="draft_keep",
                        title="Old draft",
                        instruction="Verify the old draft.",
                        depends_on_route="route_delete",
                        success_criteria=["Old success."],
                    ),
                    TestCaseDraft(
                        draft_id="draft_delete",
                        title="Delete draft",
                        instruction="Delete this draft.",
                        success_criteria=["Delete success."],
                    ),
                ],
            )
        )

        service = AgentService(max_workers=1)
        updated = service.update_suite_items(
            SuiteUpdateRequest(
                suite_id=suite.suite_id,
                routes=[
                    SuiteItemPatchRequest(
                        item_id="route_keep",
                        title="Updated route",
                        instruction="Open the updated route.",
                        checkpoint_visible_texts=["Updated"],
                    ),
                    SuiteItemPatchRequest(
                        title="New route",
                        instruction="Open the new route.",
                        checkpoint_visible_texts=["New"],
                    ),
                ],
                drafts=[
                    SuiteItemPatchRequest(
                        item_id="draft_keep",
                        title="Updated draft",
                        instruction="Verify the updated draft.",
                        depends_on_route="route_delete",
                        success_criteria=["Updated success."],
                    ),
                    SuiteItemPatchRequest(
                        title="New draft",
                        instruction="Verify the new draft.",
                        success_criteria=["New success."],
                    ),
                ],
                delete_route_ids=["route_delete"],
                delete_draft_ids=["draft_delete"],
                approve_after_edit=True,
                max_permission_mode=True,
            )
        )

        saved = case_drafts.load_suite_by_id(suite.suite_id)
        self.assertIsNotNone(saved)
        route_ids = {route.route_id for route in saved.route_fragments}
        draft_ids = {draft.draft_id for draft in saved.drafts}
        self.assertNotIn("route_delete", route_ids)
        self.assertNotIn("draft_delete", draft_ids)
        kept_route = next(route for route in saved.route_fragments if route.route_id == "route_keep")
        self.assertEqual("Updated route", kept_route.title)
        self.assertEqual("approved", kept_route.status)
        self.assertEqual("", kept_route.action_dsl)
        kept_draft = next(draft for draft in saved.drafts if draft.draft_id == "draft_keep")
        self.assertEqual("Updated draft", kept_draft.title)
        self.assertEqual("", kept_draft.depends_on_route)
        self.assertEqual("approved", kept_draft.status)
        self.assertEqual("approved", updated["summary"]["status"])
        self.assertTrue(any(route.title == "New route" for route in saved.route_fragments))
        self.assertTrue(any(draft.title == "New draft" for draft in saved.drafts))

    def test_legacy_suite_item_patch_rebuilds_canonical_steps_when_contract_changes(self) -> None:
        service = AgentService(max_workers=1)
        original = TestCaseDraft(
            draft_id="draft_legacy_patch",
            title="Original draft",
            instruction="Perform the original action.",
            success_criteria=["The original result is visible."],
            steps=[
                TestCaseDraftStep(
                    action="Open the original page.",
                    expectedResult="The original page is visible.",
                ),
                TestCaseDraftStep(
                    action="Perform the original action.",
                    expectedResult="The original result is visible.",
                ),
            ],
        )

        instruction_updated = service._apply_draft_patch(
            original,
            SuiteItemPatchRequest(
                item_id=original.draft_id,
                instruction="Perform the updated action.",
            ),
        )
        self.assertEqual(
            [
                {
                    "action": "Perform the updated action.",
                    "expectedResult": "The original result is visible.",
                }
            ],
            [step.model_dump() for step in instruction_updated.steps],
        )

        criteria_updated = service._apply_draft_patch(
            original,
            SuiteItemPatchRequest(
                item_id=original.draft_id,
                success_criteria=["The updated result is visible.", "No error is shown."],
            ),
        )
        self.assertEqual(
            [
                {
                    "action": "Perform the original action.",
                    "expectedResult": "The updated result is visible.\nNo error is shown.",
                }
            ],
            [step.model_dump() for step in criteria_updated.steps],
        )

        title_only = service._apply_draft_patch(
            original,
            SuiteItemPatchRequest(item_id=original.draft_id, title="Renamed draft"),
        )
        self.assertEqual(original.steps, title_only.steps)

    def test_full_agent_waits_for_architect_approval_and_continues_same_job(self) -> None:
        asset = route_assets.save_route_asset(
            RouteNodeAsset(
                title="Open portal",
                instruction="Open the portal workbench.",
                initial_url="https://example.test",
                end="Portal workbench",
                checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                action_dsl=_dsl("Open Portal"),
            )
        )
        suite = case_drafts.save_suite_draft(
            TestSuiteDraft(
                suite_id="suite_wait_approval",
                source_requirement="Open the portal workbench.",
                initial_url="https://example.test",
                route_fragments=[
                    RouteFragment(
                        route_id="open_portal",
                        title="Open portal",
                        instruction="Open the portal workbench.",
                        depends_on_assets=[asset.asset_id],
                        end="Portal workbench",
                        checkpoint=RouteCheckpoint(visible_texts=["Workbench"]),
                    )
                ],
            )
        )
        captured: dict[str, int] = {
            "planner_calls": 0,
            "generator_calls": 0,
            "runner_calls": 0,
        }

        async def fake_architect_agent(**kwargs: object) -> object:
            return type(
                "ArchitectResult",
                (),
                {
                    "success": True,
                    "summary": "suite",
                    "suite_id": suite.suite_id,
                    "suite": suite,
                    "raw_output": "",
                    "steps": [],
                    "error": None,
                    "model_dump": lambda self: {
                        "success": True,
                        "summary": "suite",
                        "suite_id": suite.suite_id,
                        "suite": suite.model_dump(),
                        "raw_output": "",
                        "steps": [],
                        "error": None,
                    },
                },
            )()

        def fake_runner_agent(**kwargs: object) -> RunnerResult:
            captured["runner_calls"] += 1
            return RunnerResult(success=True, summary="PASS")

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            captured["planner_calls"] += 1
            return PlannerRunResult(success=True, plan_markdown="# Open portal")

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured["generator_calls"] += 1
            return GeneratedTestResult(
                success=True,
                code="import { test } from '@playwright/test'; test('portal', async () => {});",
                action_dsl=_dsl("Open Portal"),
            )

        service = AgentService(max_workers=1)
        with (
            patch("agent.service.run_architect_agent", side_effect=fake_architect_agent),
            patch("agent.service.run_planner_agent", side_effect=fake_planner_agent),
            patch("agent.service.run_generator_agent", side_effect=fake_generator_agent),
            patch("agent.service.run_runner_agent", side_effect=fake_runner_agent),
        ):
            response = service.start_full_agent_run(
                FullAgentRunRequest(
                    case_id="case_wait_approval",
                    instruction="Open the portal workbench.",
                    initial_url="https://example.test",
                    direct_reuse_min_score=1.1,
                    suite_pipeline_mode=True,
                    require_architect_approval=True,
                )
            )
            service._futures[response.job_id].result(timeout=5)
            waiting_job = service.get_job_status(response.job_id)
            self.assertEqual("waiting_approval", waiting_job.status)
            self.assertEqual("architect_review", waiting_job.current_stage)
            self.assertEqual("pending", waiting_job.artifact_refs["approval_status"])
            self.assertEqual(0, captured["planner_calls"])
            self.assertEqual(0, captured["generator_calls"])
            self.assertEqual(0, captured["runner_calls"])

            continue_response = service.continue_full_agent_run(
                FullAgentContinueRequest(job_id=response.job_id, suite_id=suite.suite_id, approve_suite=True)
            )
            self.assertEqual(response.job_id, continue_response.job_id)
            service._futures[response.job_id].result(timeout=5)

        completed_job = service.get_job_status(response.job_id)
        self.assertEqual("completed", completed_job.status)
        self.assertEqual("approved", completed_job.artifact_refs["approval_status"])
        self.assertEqual("suite_pipeline", completed_job.result["execution_mode"])
        self.assertTrue(completed_job.result["success"])
        self.assertEqual(1, captured["planner_calls"])
        self.assertEqual(1, captured["generator_calls"])
        self.assertEqual(1, captured["runner_calls"])
        report = service.get_run_report(job_id=response.job_id).report_markdown
        self.assertIn("# 全自动 Agent 执行报告", report)


if __name__ == "__main__":
    unittest.main()
