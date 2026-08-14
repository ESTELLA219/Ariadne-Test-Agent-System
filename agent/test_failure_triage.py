import unittest

from agent.failure_triage import triage_runner_failure
from agent.runner import (
    _failure_headline,
    _runner_summary,
    target_http_failure_details,
    target_http_failure_message_zh,
)
from agent.schemas import RunnerFailureDiagnostic, RunnerResult


class FailureTriageTest(unittest.TestCase):
    TARGET_502_OUTPUT = """
Error: expect(locator).not.toContainText(expected) failed
Expected pattern: not /502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout|500 Internal Server Error|404 Not Found/i
Received string: "502 Bad Gateway Server Response Error, Please Try Again Later Security Detection Powered By SafeLine WAF"
- unexpected value "502 Bad Gateway Server Response Error, Please Try Again Later Security Detection Powered By SafeLine WAF"
"""

    def assert_single_recovery_owner(self, triage: object) -> None:
        owner = getattr(triage, "recommended_owner")
        self.assertIn(owner, {"planner", "generator", "healer", "stop"})
        active_routes = sum(
            (
                bool(getattr(triage, "should_rerun_planner")),
                bool(getattr(triage, "should_rerun_generator")),
                bool(getattr(triage, "healer_allowed")),
            )
        )
        self.assertEqual(0 if owner == "stop" else 1, active_routes)
        self.assertEqual(owner == "planner", bool(getattr(triage, "should_rerun_planner")))
        self.assertEqual(owner == "generator", bool(getattr(triage, "should_rerun_generator")))
        self.assertEqual(owner == "healer", bool(getattr(triage, "healer_allowed")))

    def test_target_502_has_clear_chinese_runner_summary(self) -> None:
        headline = _failure_headline(self.TARGET_502_OUTPUT, "")
        summary = _runner_summary(False, 1, headline)
        message = target_http_failure_message_zh(self.TARGET_502_OUTPUT)
        details = target_http_failure_details(self.TARGET_502_OUTPUT)

        self.assertIn("服务器返回 502 Bad Gateway", summary)
        self.assertIn("SafeLine WAF", summary)
        self.assertIn("不是 Playwright 脚本、账号密码或验证码错误", message)
        self.assertIn("检查 Goal URL", message)
        self.assertNotIn("expect(locator)", message)
        self.assertEqual(502, details["status"])

    def test_static_generated_http_guard_is_not_misclassified_as_outage(self) -> None:
        source_only = (
            "await expect(page.locator('body')).not.toContainText("
            "/502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout|500 Internal Server Error|404 Not Found/i);"
        )

        self.assertIsNone(target_http_failure_details(source_only))
        self.assertEqual("", target_http_failure_message_zh(source_only))

    def test_missing_generated_code_is_generator_input_failure(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="测试未启动：生成的 Playwright Test 代码未通过 Runner 执行前校验。",
                error="Runner requires generated Playwright Test code.",
                steps=["Runner requires generated Playwright Test code."],
            )
        )

        self.assertEqual("generated_spec_invalid", triage.category)
        self.assertEqual("regenerate_candidate_from_latest_failure", triage.recommended_action)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertFalse(triage.healer_allowed)
        self.assertTrue(triage.should_rerun_generator)

    def test_immutable_manifest_conflict_returns_to_generator(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Runner rejected the Action DSL before Playwright started.",
                error=(
                    "IMMUTABLE_INTENT_VALIDATION_REJECTED: "
                    "Immutable requirement hash changed after the Harness manifest was frozen."
                ),
            )
        )

        self.assertEqual("generated_spec_invalid", triage.category)
        self.assertEqual("rerun_generator_preserving_immutable_manifest", triage.recommended_action)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertFalse(triage.healer_allowed)
        self.assertFalse(triage.should_rerun_planner)
        self.assertTrue(triage.should_rerun_generator)

    def test_modal_oracle_failure_has_generator_as_the_only_owner(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Error: expectModalOpen could not find modal or drawer",
                error_context_texts=["closeModal failed for title Order details"],
            )
        )

        self.assertEqual("modal_oracle_or_helper_gap", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assertFalse(triage.requires_codebase_change)
        self.assertNotIn("extend", triage.recommended_action)

    def test_pure_modal_close_interaction_has_healer_as_the_only_owner(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="closeModal failed because the drawer close button remained covered",
                error_context_texts=["Could not close drawer on the current active page"],
            )
        )

        self.assertEqual("helper_gap", triage.category)
        self.assertEqual("healer", triage.recommended_owner)
        self.assertTrue(triage.healer_allowed)
        self.assertFalse(triage.should_rerun_generator)
        self.assert_single_recovery_owner(triage)

    def test_generic_assertion_oracle_failure_has_generator_as_the_only_owner(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="AssertionError: expected page to contain the requested completed status",
                error="Expected: completed; Actual: pending",
            )
        )

        self.assertEqual("assertion_or_oracle_gap", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)
        self.assert_single_recovery_owner(triage)

    def test_action_completion_failure_stays_fully_automatic(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Error: expect(locator).toBeVisible failed after save",
                error_context_texts=["Expected 保存成功 to be visible"],
            )
        )

        self.assertEqual("action_outcome_oracle_gap", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assertFalse(triage.requires_codebase_change)
        self.assert_single_recovery_owner(triage)

    def test_forbidden_browser_side_evaluate_is_generator_input_failure(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="测试未启动：生成的 Playwright Test 代码未通过 Runner 执行前校验。",
                error="Browser-side evaluate is not allowed.",
                steps=["Browser-side evaluate is not allowed."],
            )
        )

        self.assertEqual("generated_spec_invalid", triage.category)
        self.assertEqual("regenerate_candidate_from_latest_failure", triage.recommended_action)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertFalse(triage.healer_allowed)
        self.assertTrue(triage.should_rerun_generator)
        self.assert_single_recovery_owner(triage)

    def test_clean_context_notice_does_not_make_timeout_auth_failure(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Test timeout of 120000ms exceeded.",
                steps=[
                    "Runner will start with a clean browser context and will not reuse saved Playwright storage state.",
                    "Runner evidence file: screenshots/agriculture-row-3-detail-dialog.png",
                ],
            )
        )

        self.assertNotEqual("auth_or_session", triage.category)

    def test_evidence_screenshot_timeout_is_helper_gap(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Test timeout of 120000ms exceeded.",
                stdout=(
                    "Evidence full-page screenshot failed for final.png; retrying viewport screenshot. "
                    "page.screenshot timed out"
                ),
            )
        )

        self.assertEqual("helper_gap", triage.category)
        self.assertEqual("healer", triage.recommended_owner)
        self.assertEqual("run_healer_once", triage.recommended_action)
        self.assertTrue(triage.healer_allowed)

    def test_locator_click_timeout_in_helper_stack_stays_auto_repairable(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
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
        )

        self.assertEqual("timing_or_page_state", triage.category)
        self.assertEqual("run_healer_once_with_latest_click_evidence", triage.recommended_action)
        self.assertEqual("healer", triage.recommended_owner)
        self.assertTrue(triage.healer_allowed)
        self.assertFalse(triage.should_rerun_generator)
        self.assertFalse(triage.requires_codebase_change)
        self.assertNotEqual("extend_helper_or_add_dsl_capability", triage.recommended_action)
        self.assert_single_recovery_owner(triage)

    def test_no_visible_candidate_requires_live_reexploration(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Test failed: Error: No visible candidate locator found",
                error="Error: No visible candidate locator found",
                error_context_texts=[
                    "Error: No visible candidate locator found\n"
                    "at clickVisibleTextMaybeSwitchPage (generated.spec.ts:76:18)\n"
                    "Page snapshot shows a textbox containing the requested keyword and a visible product entry."
                ],
            )
        )

        self.assertEqual("planner_observation_gap", triage.category)
        self.assertEqual("refresh_planner_observation", triage.recommended_action)
        self.assertEqual("planner", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_structured_locator_failure_beats_incidental_auth_history(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Runner failed after login completed.",
                error_context_texts=[
                    'AGENT_RUNNER_DIAGNOSTIC:{"failure_type":"LOCATOR_NOT_FOUND",'
                    '"failure_stage":"expand_sidebar_group_postcondition"}',
                    "Login form and TEST_USERNAME appeared in earlier setup evidence.",
                ],
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="LOCATOR_NOT_FOUND",
                        failure_stage="expand_sidebar_group_postcondition",
                        message="No candidate matched the semantic target.",
                    )
                ],
            )
        )

        self.assertEqual("locator_resolution", triage.category)
        self.assertEqual("run_healer_once", triage.recommended_action)
        self.assertEqual("healer", triage.recommended_owner)
        self.assertFalse(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)

    def test_login_timeout_with_visible_chooser_is_not_locator_failure(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Error: Login did not reach a post-login state within 60000ms.",
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="PORTAL_SELECTION_REQUIRED",
                        failure_stage="loginWithFields",
                        message="Visible destination chooser is present after login submission.",
                        current_url="https://example.test/#/login",
                        candidates=[{"text": "Orchid Test Space", "visible": True}],
                    )
                ],
            )
        )

        self.assertEqual("post_login_intermediate_state", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_structured_postcondition_on_authenticated_page_does_not_restart_planner(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Expected page, dialog, drawer, or content panel to contain: 门户选择",
                error_context_texts=[
                    '- generic [ref=e401]: 政务门户\n- generic [ref=e403]: 工作台'
                ],
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="POSTCONDITION_FAILED",
                        failure_stage="expectPageOrPanelContains",
                        message="Expected page to contain 门户选择",
                        current_url="https://example.test/#/workbench/index",
                        page_title="工作台",
                    )
                ],
            )
        )

        self.assertEqual("postcondition_oracle_gap", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertFalse(triage.should_rerun_planner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_aria_ref_e401_is_not_auth_failure_but_real_http_401_is(self) -> None:
        aria_triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Business assertion timed out.",
                error_context_texts=['- generic [ref=e401]: Workbench'],
            )
        )
        http_triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="HTTP status: 401 unauthorized",
            )
        )

        self.assertNotEqual("auth_or_session", aria_triage.category)
        self.assertEqual("auth_or_session", http_triage.category)

    def test_portal_chooser_on_login_url_is_post_login_intermediate_state(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Error: expect(page).not.toHaveURL(expected) failed",
                stdout=(
                    "Expected pattern: not /#\\/login|\\/login/i\n"
                    "Received string: https://portal.example.test/#/login"
                ),
                error_context_texts=[
                    '- text: "请选择门户"\n- text: "运营门户"\n- text: "政务门户"\n- text: "指挥中心"'
                ],
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="POSTCONDITION_FAILED",
                        failure_stage="expectUrlContains",
                        message="Login URL assertion failed on the portal chooser.",
                    )
                ],
            )
        )

        self.assertEqual("post_login_intermediate_state", triage.category)
        self.assertEqual("regenerate_candidate_with_visible_destination", triage.recommended_action)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertFalse(triage.should_rerun_planner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_execution_context_diagnostic_routes_to_generator_and_healer(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="Business search did not run because the active page was not ready.",
                steps=[
                    'Runner structured failure: {"failure_type":"PORTAL_SELECTION_REQUIRED",'
                    '"failure_stage":"searchAndSelectResult"}'
                ],
            )
        )

        self.assertEqual("execution_context_recovery", triage.category)
        self.assertEqual("restore_execution_context_then_replay_failed_action", triage.recommended_action)
        self.assertEqual("healer", triage.recommended_owner)
        self.assertFalse(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)
        self.assertTrue(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_deep_page_precondition_miss_requires_live_reexploration_before_healer(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="The current active page does not satisfy the table precondition.",
                steps=[
                    'Runner structured failure: {"failure_type":"PRECONDITION_NOT_MET",'
                    '"failure_stage":"execution_context_guard:table",'
                    '"current_url":"https://example.test/app/#/orders/detail"}'
                ],
            )
        )

        self.assertEqual("execution_context_recovery", triage.category)
        self.assertEqual(
            "reexplore_active_page_then_restore_precondition_and_replay_failed_action",
            triage.recommended_action,
        )
        self.assertEqual("planner", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)

    def test_explicit_mfa_blocker_is_not_sent_back_to_healer(self) -> None:
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="HUMAN_BLOCKED:CAPTCHA_OR_MFA 页面明确要求 MFA。",
            )
        )

        self.assertEqual("auth_environment_blocker", triage.category)
        self.assertEqual("stop", triage.recommended_owner)
        self.assertTrue(triage.is_environment_blocker)
        self.assertFalse(triage.healer_allowed)
        self.assert_single_recovery_owner(triage)


if __name__ == "__main__":
    unittest.main()
