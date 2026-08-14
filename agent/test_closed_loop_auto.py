from __future__ import annotations

import unittest
from unittest.mock import patch

from agent.healing import _blocked_reason
from agent.service import (
    AgentService,
    _auto_recovery_cycle_limit,
    _closed_loop_blocking_outcome,
    _closed_loop_resume_stage,
    _closed_loop_strategy_fingerprint,
)
from agent.service_schemas import FullAgentRunRequest


class ClosedLoopAutoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = AgentService(recover_persisted_jobs=False)

    def test_closed_loop_caps_inner_recovery_before_starting_a_fresh_round(self) -> None:
        request = FullAgentRunRequest(
            instruction="检查消息列表筛选区",
            case_id="case-1",
            closed_loop_required=True,
            auto_recovery_max_cycles=5,
        )

        self.assertEqual(1, _auto_recovery_cycle_limit(request))

    def test_formal_full_auto_item_executes_once_even_with_legacy_flag(self) -> None:
        request = FullAgentRunRequest(
            instruction="Verify the requested record.",
            case_id="case-single-layer",
            closed_loop_required=True,
        )
        failed = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failure_reason": "Candidate #3 failed Runner.",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_run_full_agent_item_once", return_value=failed) as run_once,
        ):
            result = self.service._run_full_agent_item(
                request=request,
                job_id="job-single-layer",
                case_id="case-single-layer",
                instruction=request.instruction,
            )

        self.assertFalse(result["final_success"])
        self.assertEqual(1, result["closed_loop_rounds"])
        self.assertEqual(1, run_once.call_count)

    def test_internal_automation_failure_starts_a_fresh_round_instead_of_returning(self) -> None:
        request = FullAgentRunRequest(
            instruction="检查消息列表筛选区",
            case_id="case-1",
            closed_loop_required=True,
        )
        failed = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failure_reason": "generated assertion did not match",
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[failed, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-1",
                case_id="case-1",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        self.assertEqual(2, result["closed_loop_rounds"])
        self.assertEqual("case-1", run_once.call_args_list[0].kwargs["case_id"])
        self.assertEqual("case-1__closed_loop_2", run_once.call_args_list[1].kwargs["case_id"])

    def test_capture_contract_gap_triggers_bounded_internal_planner_retry(self) -> None:
        request = FullAgentRunRequest(
            instruction="购买后退票并检查同一业务记录",
            case_id="case-capture",
            closed_loop_required=True,
            closed_loop_max_rounds=2,
        )
        missing_capture = {
            "final_success": False,
            "terminal_status": "CASE_DEFINITION_VALIDATION_FAILED",
            "failure_reason": "internal contract gate",
            "semantic_contract_gaps": ["本次业务对象捕获证据（capture_order_number）"],
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[missing_capture, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-capture",
                case_id="case-capture",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        self.assertEqual(2, run_once.call_count)
        self.assertIn(
            "capture_order_number",
            run_once.call_args_list[1].kwargs["contract_recovery_feedback"],
        )

    def test_any_action_contract_gap_triggers_bounded_internal_planner_retry(self) -> None:
        request = FullAgentRunRequest(
            instruction="Refund the requested ticket and verify the refunded state.",
            case_id="case-business-action-gap",
            closed_loop_required=True,
            closed_loop_max_rounds=2,
        )
        missing_action = {
            "final_success": False,
            "terminal_status": "CASE_DEFINITION_VALIDATION_FAILED",
            "failed_stage": "Generator",
            "failure_reason": "internal action coverage gate",
            "semantic_contract_gaps": ["业务动作“refund”"],
            "plan_markdown": "# Plan\nRefund the requested ticket and verify the refunded state.",
            "planner_success": True,
            "action_dsl": '{"steps":[{"action":"expect_text_visible","text":"Refunded"}]}',
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[missing_action, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-business-action-gap",
                case_id="case-business-action-gap",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        self.assertEqual(2, run_once.call_count)
        feedback = run_once.call_args_list[1].kwargs["contract_recovery_feedback"]
        self.assertIn("required_contract_gaps=业务动作“refund”", feedback)
        self.assertIn("Preserve the original business actions", feedback)
        self.assertEqual("generator", run_once.call_args_list[1].kwargs["recovery_stage"])
        self.assertIn(
            "Refund the requested ticket",
            run_once.call_args_list[1].kwargs["planner_checkpoint"]["plan_markdown"],
        )

    def test_runner_generator_failure_reuses_successful_planner_checkpoint(self) -> None:
        request = FullAgentRunRequest(
            instruction="Open row 7 and inspect its details.",
            case_id="case-checkpoint",
            closed_loop_required=True,
            closed_loop_max_rounds=2,
        )
        failed = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "Runner",
            "failure_reason": "the generated flow returned to the workbench",
            "plan_markdown": "# Plan\nOpen the row whose serial number is 7.",
            "planner_success": True,
            "triage": {
                "should_rerun_planner": False,
                "should_rerun_generator": True,
                "recommended_owner": "generator_renderer",
            },
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job") as update_job,
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[failed, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-checkpoint",
                case_id="case-checkpoint",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        retry = run_once.call_args_list[1].kwargs
        self.assertEqual("generator", retry["recovery_stage"])
        self.assertEqual(
            "# Plan\nOpen the row whose serial number is 7.",
            retry["planner_checkpoint"]["plan_markdown"],
        )
        recovery_event = update_job.call_args_list[-1].kwargs
        self.assertEqual(
            "resume_generator_from_planner_checkpoint",
            recovery_event["harness_event_data"]["decision"],
        )

    def test_resume_stage_restarts_planner_only_when_observation_is_invalidated(self) -> None:
        result = {
            "failed_stage": "Runner",
            "plan_markdown": "# Plan\nOpen the requested record.",
            "triage": {
                "should_rerun_planner": True,
                "should_rerun_generator": True,
                "recommended_owner": "planner",
            },
        }

        self.assertEqual("planner", _closed_loop_resume_stage(result))

    def test_capture_evidence_gap_returns_to_planner_but_static_coverage_gap_does_not(self) -> None:
        base = {
            "failed_stage": "Generator",
            "plan_markdown": "# Plan\nCreate the record and use its identifier.",
        }

        self.assertEqual(
            "planner",
            _closed_loop_resume_stage(
                {**base, "semantic_contract_gaps": ["本次业务对象捕获证据（capture_order_number）"]}
            ),
        )
        self.assertEqual(
            "generator",
            _closed_loop_resume_stage({**base, "semantic_contract_gaps": ["业务值“7”"]}),
        )

    def test_same_failure_with_a_new_strategy_preserves_active_page_evidence(self) -> None:
        request = FullAgentRunRequest(
            instruction="Open the requested record and verify its status.",
            case_id="case-strategy-switch",
            closed_loop_required=True,
            closed_loop_max_rounds=3,
            closed_loop_max_repeated_failures=2,
        )
        first = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "runner",
            "failure_reason": "target control was not actionable",
            "generated_code": "test('first strategy', async ({ page }) => { await page.getByRole('button').click(); });",
            "healing_input": {
                "failure": {"type": "TARGET_NOT_ACTIONABLE", "stage": "click", "message": "target control was not actionable"},
                "activePage": {
                    "url": "https://example.test/records",
                    "title": "Records",
                    "accessibilitySnapshot": "- heading 'Records'\n- button 'Open record'",
                },
            },
        }
        second = {
            **first,
            "generated_code": "test('second strategy', async ({ page }) => { await page.getByText('Open record').click(); });",
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[first, second, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-strategy-switch",
                case_id="case-strategy-switch",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        self.assertEqual(3, result["closed_loop_rounds"])
        self.assertEqual(3, run_once.call_count)
        feedback = run_once.call_args_list[2].kwargs["contract_recovery_feedback"]
        self.assertIn("target control was not actionable", feedback)
        self.assertIn("active_page_url=https://example.test/records", feedback)
        self.assertIn("button 'Open record'", feedback)
        self.assertIn("Do not repeat an equivalent plan", feedback)

    def test_rewritten_planner_prose_does_not_disguise_same_executable_strategy(self) -> None:
        shared = {
            "failed_stage": "runner",
            "generated_code": "test('same', async ({ page }) => { await page.getByRole('button').click(); });",
            "action_dsl": '{"steps":[{"action":"click_text","text":"Open"}]}',
        }

        first = _closed_loop_strategy_fingerprint(
            {**shared, "plan_markdown": "# Plan\nOpen the record."}
        )
        annotated_retry = _closed_loop_strategy_fingerprint(
            {
                **shared,
                "plan_markdown": (
                    "# Plan\nOpen the record.\n"
                    "INTERNAL_RECOVERY_ROUND=2\nstrategy_fingerprint=changed-metadata-only"
                ),
            }
        )

        self.assertEqual(first, annotated_retry)

    def test_same_failure_with_a_new_strategy_is_not_stopped_as_replay(self) -> None:
        request = FullAgentRunRequest(
            instruction="Open the requested record and verify its status.",
            case_id="case-strategy-switch",
            closed_loop_required=True,
            closed_loop_max_rounds=3,
            closed_loop_max_repeated_failures=2,
        )
        first = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "runner",
            "failure_reason": "target control was not actionable",
            "generated_code": "test('first strategy', async ({ page }) => { await page.getByRole('button').click(); });",
            "healing_input": {
                "failure": {"type": "TARGET_NOT_ACTIONABLE", "stage": "click", "message": "target control was not actionable"},
                "activePage": {"url": "https://example.test/records", "title": "Records"},
            },
        }
        second = {
            **first,
            "generated_code": "test('second strategy', async ({ page }) => { await page.getByText('Open record').click(); });",
        }
        passed = {
            "final_success": True,
            "terminal_status": "PASSED",
            "final_generated_code": "verified",
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=[first, second, passed]) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-strategy-switch",
                case_id="case-strategy-switch",
                instruction=request.instruction,
            )

        self.assertTrue(result["final_success"])
        self.assertEqual(3, result["closed_loop_rounds"])
        self.assertEqual(3, run_once.call_count)
        feedback = run_once.call_args_list[2].kwargs["contract_recovery_feedback"]
        self.assertIn("target control was not actionable", feedback)
        self.assertIn("active_page_url=https://example.test/records", feedback)
        self.assertIn("Do not repeat an equivalent plan", feedback)

    def test_human_blocked_is_an_allowed_terminal_outcome(self) -> None:
        request = FullAgentRunRequest(
            instruction="登录后检查页面",
            case_id="case-1",
            closed_loop_required=True,
        )
        blocked = {
            "final_success": False,
            "terminal_status": "HUMAN_BLOCKED",
            "healing_outcome": {"requiredAction": "请完成人脸验证。"},
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_run_full_agent_item_once", return_value=blocked) as run_once,
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-1",
                case_id="case-1",
                instruction=request.instruction,
            )

        self.assertEqual("HUMAN_BLOCKED", result["terminal_status"])
        self.assertEqual(1, run_once.call_count)

    def test_round_limit_stays_an_internal_automation_failure(self) -> None:
        request = FullAgentRunRequest(
            instruction="检查消息列表基础能力",
            case_id="case-1",
            closed_loop_required=True,
            closed_loop_max_rounds=2,
            closed_loop_max_repeated_failures=5,
        )
        failures = [
            {
                "final_success": False,
                "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                "failure_reason": "first semantic failure",
            },
            {
                "final_success": False,
                "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                "failure_reason": "different semantic failure",
            },
        ]

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", side_effect=failures) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-1",
                case_id="case-1",
                instruction=request.instruction,
            )

        self.assertEqual(2, run_once.call_count)
        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", result["terminal_status"])
        self.assertFalse(result["healing_outcome"]["testerVisible"])
        self.assertTrue(result["healing_outcome"]["internalOnly"])
        self.assertFalse(result["publish_test_result"])
        self.assertFalse(result["internal_recovery_pending"])
        self.assertEqual("round_limit", result["closed_loop_stop_reason"])
        self.assertFalse(result["final_code_verified"])

    def test_repeated_unresolved_test_data_becomes_test_data_blocker(self) -> None:
        request = FullAgentRunRequest(
            instruction="检查已知消息记录",
            case_id="case-1",
            closed_loop_required=True,
            closed_loop_max_rounds=5,
            closed_loop_max_repeated_failures=2,
        )
        failed = {
            "final_success": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failure_reason": (
                "FINAL_DSL_VALIDATION_REJECTED: unresolved placeholder 'knownMessageText'; "
                "TEST_DATA_REQUIRED"
            ),
        }

        with (
            patch.object(self.service, "_raise_if_cancelled"),
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item_once", return_value=failed) as run_once,
            patch("agent.service._closed_loop_retry_delay_seconds", return_value=0),
        ):
            result = self.service._run_full_agent_item_with_legacy_closed_loop(
                request=request,
                job_id="job-1",
                case_id="case-1",
                instruction=request.instruction,
            )

        self.assertEqual(2, run_once.call_count)
        self.assertEqual("HUMAN_BLOCKED", result["terminal_status"])
        self.assertEqual("TEST_DATA_REQUIRED", result["healing_outcome"]["reason"])
        self.assertIn("具体记录", result["healing_outcome"]["requiredAction"])
        self.assertEqual("repeated_failure", result["closed_loop_stop_reason"])

    def test_structured_locator_failure_is_not_overwritten_by_healer_test_data_text(self) -> None:
        reason, summary, required_action = _closed_loop_blocking_outcome(
            {
                "failure_reason": (
                    'AGENT_RUNNER_DIAGNOSTIC:{"failure_type":"TEXT_ALIAS_MISMATCH",'
                    '"failure_stage":"click_table_row_action_button",'
                    '"message":"No visible button matched 查看"}'
                ),
                "final_runner": {
                    "failure_diagnostics": [
                        {
                            "failure_type": "TEXT_ALIAS_MISMATCH",
                            "failure_stage": "click_table_row_action_button",
                            "message": "No visible button matched 查看",
                        }
                    ]
                },
                "healing_outcome": {
                    "maintenanceMessage": "Healer prompt mentioned TEST_DATA_REQUIRED as an unrelated fallback."
                },
            },
            "repeated_failure",
        )

        self.assertEqual("AUTOMATION_REVIEW_REQUIRED", reason)
        self.assertIn("结构化失败", summary)
        self.assertIn("业务操作对应的按钮", required_action)
        self.assertNotIn("具体记录", required_action)

    def test_closed_loop_auto_requires_an_existing_case(self) -> None:
        with self.assertRaisesRegex(ValueError, "已经存在的单个用例"):
            self.service.start_full_agent_run(
                FullAgentRunRequest(
                    instruction="把一个大需求自动拆开并运行",
                    closed_loop_required=True,
                )
            )

    def test_existing_single_case_auto_skips_architect_and_forces_planner_generator(self) -> None:
        request = FullAgentRunRequest(
            instruction="检查消息列表筛选区",
            case_id="case-1",
            platform_ephemeral=True,
            closed_loop_required=True,
        )
        passed = {
            "kind": "case",
            "case_id": "case-1",
            "final_success": True,
            "terminal_status": "PASSED",
            "failed_stage": "",
            "failure_reason": "",
        }

        with (
            patch.object(self.service, "_update_job"),
            patch.object(self.service, "_run_full_agent_item", return_value=passed) as run_item,
            patch.object(self.service, "_write_full_agent_report_and_update_job"),
            patch("agent.service.run_architect_agent", side_effect=AssertionError("Architect must not run in Auto")),
        ):
            result = self.service._run_full_agent_job(request, job_id="job-1")

        self.assertTrue(result["success"])
        self.assertTrue(run_item.call_args.kwargs["force_planner_generator"])

    def test_password_change_and_face_verification_are_explicit_human_blockers(self) -> None:
        password_reason, password_action, _ = _blocked_reason("首次登录必须修改密码后才能继续")
        face_reason, face_action, _ = _blocked_reason("当前系统要求完成人脸验证")

        self.assertEqual("PASSWORD_CHANGE_REQUIRED", password_reason)
        self.assertIn("密码修改", password_action)
        self.assertEqual("FACE_VERIFICATION_REQUIRED", face_reason)
        self.assertIn("人脸验证", face_action)


if __name__ == "__main__":
    unittest.main()
