from __future__ import annotations

import asyncio
import inspect
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent.failure_triage import (
    apply_unknown_failure_policy,
    normalized_failure_category,
)
from agent.healer import finalize_healer_result
from agent.healing import (
    build_healing_input,
    build_immutable_expectation_manifest,
    validate_immutable_manifest,
    validate_immutable_expectations,
)
from agent.mcp_server import (
    run_healer,
    start_auto_agent_run,
    start_case_run,
    start_full_agent_run,
    start_platform_batch_auto,
)
from agent.orchestrator import run_test_agent_orchestrator
from agent.repair_memory import build_repair_episode_export, code_hash
from agent.schemas import (
    DslPatch,
    FailureTriageResult,
    HealerRunResult,
    HealingInput,
    RepairAttempt,
    RunnerFailureDiagnostic,
    RunnerResult,
)
from agent.service import AgentService
from agent.service_schemas import CaseState, HealerRequest
from agent.service_store import harness_event, save_case_state


def _dsl(*steps: dict[str, object]) -> str:
    return json.dumps({"steps": list(steps), "notes": []}, ensure_ascii=False)


def _code(*lines: str) -> str:
    body = "\n".join(f"  {line}" for line in lines)
    return (
        "import { test, expect } from '@playwright/test';\n"
        "import { clickTableRowAction, expectPageOrPanelContains } from '../helpers';\n"
        "test('harness', async ({ page }) => {\n"
        f"{body}\n"
        "});\n"
    )


class HarnessEngineeringTests(unittest.TestCase):
    def test_manifest_freezes_requirement_context_and_business_identity(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement="查看统一订单序号为 6 的详情",
            generation_context={"token": "top-secret", "parentVersion": "v-1"},
            frozen_at="2026-08-05T00:00:00",
        )
        serialized = manifest.model_dump_json(by_alias=True)

        self.assertEqual("2026-08-05T00:00:00", manifest.frozen_at)
        self.assertTrue(manifest.original_requirement_hash)
        self.assertTrue(manifest.generation_context_hash)
        self.assertIn("6", manifest.protected_values)
        self.assertNotIn("查看", manifest.protected_values)
        self.assertNotIn("详情", manifest.protected_values)
        self.assertNotIn("top-secret", serialized)

    def test_manifest_does_not_protect_platform_generation_constraints_as_business_values(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement=(
                "请为以下平台用例生成 Runner 可验证的、自包含 Playwright TypeScript 测试代码。\n"
                "预期：登录后出现门户选择\n"
                "1. 必须从平台所选环境的初始 URL 开始，自包含地完成登录、导航、数据准备。\n"
                "2. 前置条件仅作为本次代码生成输入，不构成批量运行时依赖。\n"
                "3. 输出必须是一个可由平台原生批量运行器独立执行的完整 .spec.ts 用例。"
            )
        )

        self.assertEqual(["门户选择"], manifest.protected_values)

    def test_manifest_uses_clause_structure_for_unseen_generation_wording(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement=(
                "从配置地址开始，独立完成认证、导航和数据准备。\n"
                "生成结果应为可批量执行的完整测试文件。\n"
                "业务结果：认证后显示‘门户入口’。"
            )
        )

        self.assertEqual(["门户入口"], manifest.protected_values)

    def test_manifest_accepts_lossless_candidate_list_encoding(self) -> None:
        requirement = (
            "预期：登录后出现“门户选择、请选择门户、选择门户、政务门户”，"
            "并点击政务门户进入目标页面"
        )
        manifest = build_immutable_expectation_manifest(requirement=requirement)
        candidate_dsl = _dsl(
            {
                "action": "expect_any_text_visible",
                "texts": ["门户选择", "请选择门户", "选择门户", "政务门户"],
            },
            {"action": "click_menu_item", "text": "政务门户"},
        )
        candidate_code = _code(
            "await expectPageOrPanelContains(page, ['门户选择', '请选择门户', '选择门户', '政务门户']);",
            "await clickMenuItem(page, '政务门户');",
        )

        self.assertIsNone(
            validate_immutable_manifest(
                manifest,
                requirement=requirement,
                candidate_dsl=candidate_dsl,
                candidate_code=candidate_code,
            )
        )

    def test_legacy_manifest_procedural_values_are_ignored_by_structural_gate(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement="预期：登录后出现门户入口"
        ).model_copy(
            update={
                "protected_values": [
                    "门户入口",
                    "地完成认证",
                    "本次生成输入",
                ]
            }
        )

        self.assertIsNone(
            validate_immutable_manifest(
                manifest,
                requirement="预期：登录后出现门户入口",
                candidate_dsl=_dsl(
                    {"action": "expect_any_text_visible", "texts": ["门户入口"]}
                ),
                candidate_code=_code(
                    "await expectPageOrPanelContains(page, ['门户入口']);"
                ),
            )
        )

    def test_manifest_preserves_return_navigation_as_an_action_not_visible_text(self) -> None:
        requirement = "\u8fd4\u56de\u5217\u8868\u6216\u4e0a\u4e00\u5c42\u9875\u9762"
        manifest = build_immutable_expectation_manifest(requirement=requirement)
        candidate_dsl = _dsl(
            {"action": "return_from_detail", "title": "\u67e5\u770b\u8be6\u60c5"},
            {"action": "expect_page_interactive"},
        )
        candidate_code = _code(
            "await returnFromDetail(page, { title: '\u67e5\u770b\u8be6\u60c5' });",
            "await expect(page.locator('body')).toBeVisible();",
        )

        self.assertNotIn("\u5217\u8868\u6216\u4e0a\u4e00\u5c42\u9875\u9762", manifest.protected_values)
        self.assertIn("return_from_detail", manifest.required_actions)
        self.assertIsNone(
            validate_immutable_manifest(
                manifest,
                requirement=requirement,
                candidate_dsl=candidate_dsl,
                candidate_code=candidate_code,
            )
        )

        removal_error = validate_immutable_manifest(
            manifest,
            requirement=requirement,
            candidate_dsl=_dsl({"action": "expect_page_interactive"}),
            candidate_code=_code("await expect(page.locator('body')).toBeVisible();"),
        )
        self.assertIn("target/action", removal_error or "")

    def test_manifest_allows_view_alias_but_rejects_action_removal(self) -> None:
        original_dsl = _dsl(
            {
                "action": "click_table_row_action",
                "row": 1,
                "actionSemantic": "view-detail",
                "actionText": "查看详情",
            }
        )
        healing_input = build_healing_input(
            requirement="从消息列表中任意选择一条消息查看详情。",
            planner_markdown="# plan",
            action_dsl=original_dsl,
            playwright_code=_code(
                "await clickTableRowAction(page, { row: 1, actionSemantic: 'view-detail', actionText: '查看详情' });"
            ),
            runner=RunnerResult(success=False, error="locator mismatch"),
        )

        alias_error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=_dsl(
                {"action": "click_text", "text": "查看", "scopeText": "消息列表"}
            ),
            candidate_code=_code(
                "activePage = await clickTextAndMaybeSwitchPage(page, '查看', { scopeText: '消息列表' });"
            ),
        )
        removed_error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=_dsl({"action": "expect_page_interactive"}),
            candidate_code=_code(
                "await expect(page.locator('body')).toBeVisible();"
            ),
        )

        self.assertIsNone(alias_error)
        self.assertIn("target/action", removed_error or "")

    def test_legacy_healing_payload_without_new_fields_remains_readable(self) -> None:
        current = build_healing_input(
            requirement="检查页面可交互",
            planner_markdown="# plan",
            action_dsl=_dsl({"action": "expect_page_interactive"}),
            playwright_code=_code(
                "await expect(page.locator('body')).toBeVisible();"
            ),
            runner=RunnerResult(success=False, error="timeout"),
        ).model_dump(mode="json", by_alias=True, exclude_none=True)
        current["requirement"].pop("immutableManifest", None)

        restored = HealingInput.model_validate(current)

        self.assertIsNone(restored.requirement.immutable_manifest)
        self.assertEqual([], restored.repair_history)

    def test_unknown_policy_and_normalized_reporting_are_deterministic(self) -> None:
        triage = FailureTriageResult(
            category="unknown",
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
        )

        stopped = apply_unknown_failure_policy(triage, "stop")
        diagnostic = apply_unknown_failure_policy(
            triage, "single_diagnostic_heal"
        )

        self.assertFalse(stopped.healer_allowed)
        self.assertEqual("stop", stopped.recommended_owner)
        self.assertTrue(diagnostic.healer_allowed)
        self.assertEqual(
            "APPLICATION_BUG",
            normalized_failure_category("business_assertion", terminal_status="SUT_DEFECT"),
        )
        self.assertEqual(
            "TEST_IMPLEMENTATION_ERROR",
            normalized_failure_category("business_assertion"),
        )

    def test_full_spec_regeneration_can_be_disabled_per_entrypoint(self) -> None:
        action_dsl = _dsl(
            {"action": "expect_page_or_panel_contains", "texts": ["搜索"]}
        )
        original_code = _code(
            *[f"const originalValue{index} = {index};" for index in range(40)],
            "await expectPageOrPanelContains(page, ['搜索']);",
        )
        regenerated_code = _code(
            *[f"const regeneratedValue{index} = {index};" for index in range(40)],
            "await expectPageOrPanelContains(page, ['搜索']);",
        )
        healing_input = build_healing_input(
            requirement="检查搜索按钮可见",
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=original_code,
            runner=RunnerResult(
                success=False,
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="POSTCONDITION_FAILED",
                        failure_stage="expectPageOrPanelContains",
                        message="presentation mismatch",
                        code_location="generated.spec.ts:4:1",
                    )
                ],
            ),
        )

        result = finalize_healer_result(
            HealerRunResult(
                success=True,
                healed_code=regenerated_code,
                healed_action_dsl=action_dsl,
            ),
            healing_input=healing_input,
            original_action_dsl=action_dsl,
            original_code=original_code,
            allow_full_spec_regeneration=False,
        )

        self.assertFalse(result.success)
        self.assertEqual("FULL_SPEC_REGENERATION", result.patch_scope)
        self.assertIn("disabled", result.error or "")

    def test_repair_episode_is_run_scoped_redacted_and_runner_verified(self) -> None:
        before = _code("await expect(page.locator('body')).toBeVisible();")
        after = _code(
            "await expectPageOrPanelContains(page, ['订单']);"
        )
        healing_input = build_healing_input(
            requirement="检查订单页面",
            planner_markdown="# plan",
            action_dsl=_dsl(
                {"action": "expect_page_or_panel_contains", "texts": ["订单"]}
            ),
            playwright_code=before,
            runner=RunnerResult(success=False, error="token=top-secret"),
        )
        patch_item = DslPatch(
            failureFingerprint=healing_input.failure.fingerprint,
            actionIndex=0,
            changes={"texts": ["订单"]},
            reason="repair assertion scope",
            expectedEffect="stable postcondition",
        )
        history = [
            RepairAttempt(
                attempt=1,
                failureFingerprint=healing_input.failure.fingerprint,
                strategy="dsl_parameters",
                patches=[patch_item],
                runnerSuccess=True,
            )
        ]
        healer = HealerRunResult(
            success=True,
            healed_code=after,
            patches=[patch_item],
            patch_scope="DSL_PATCH",
            before_code_hash=code_hash(before),
            after_code_hash=code_hash(after),
            immutable_expectations_preserved=True,
        )

        episode = build_repair_episode_export(
            healing_input=healing_input,
            triage=FailureTriageResult(
                category="helper_gap",
                normalized_category="TEST_IMPLEMENTATION_ERROR",
            ),
            healer=healer,
            runner=RunnerResult(success=True),
            repair_history=history,
            before_code=before,
            after_code=after,
            action_dsl=_dsl(
                {"action": "expect_page_or_panel_contains", "texts": ["订单"]}
            ),
            initial_url="https://example.test/orders?token=top-secret",
            job_id="job-secret",
            case_id="case-secret",
        )

        self.assertIsNotNone(episode)
        payload = episode.model_dump(mode="json", by_alias=True, exclude_none=True)  # type: ignore[union-attr]
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertEqual("PASSED", payload["verificationStatus"])
        self.assertEqual("candidate", payload["capabilityCandidate"]["status"])
        self.assertNotIn("successCount", payload["capabilityCandidate"])
        self.assertNotIn("top-secret", serialized)
        self.assertNotIn("example.test", serialized)

        unverified = build_repair_episode_export(
            healing_input=healing_input,
            triage=None,
            healer=healer,
            runner=RunnerResult(success=True),
            repair_history=[history[0].model_copy(update={"runner_success": None})],
            before_code=before,
            after_code=after,
            action_dsl="",
            initial_url="",
        )
        self.assertIsNone(unverified)

    def test_timeline_redacts_credentials_and_preserves_stale_updates(self) -> None:
        redacted = harness_event(
            stage="runner",
            event_type="failure_triaged",
            reason="token=top-secret",
            artifact_references={
                "authorization": "Bearer abc123",
                "cookie": "sid=abc123",
                "url": "https://example.test/?token=top-secret",
            },
        ).model_dump_json(by_alias=True)
        self.assertNotIn("top-secret", redacted)
        self.assertNotIn("abc123", redacted)

        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "agent.service_store.CASE_STATE_DIR", Path(temp_dir)
        ):
            stale = CaseState(case_id="case-1", requirement="检查页面")
            save_case_state(stale)
            service = AgentService(max_workers=1)
            try:
                service._update_case(
                    stale,
                    stage="runner",
                    message="first",
                    harness_event_data={"event_type": "runner_started"},
                )
                final = service._update_case(
                    stale,
                    stage="healer",
                    message="second",
                    harness_event_data={"event_type": "repair_candidate_created"},
                )
            finally:
                service._executor.shutdown(wait=True)

        self.assertEqual(
            ["runner_started", "repair_candidate_created"],
            [item.event_type for item in final.harness_timeline],
        )

    def test_healer_rejects_replacement_of_frozen_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "agent.service_store.CASE_STATE_DIR", Path(temp_dir)
        ):
            frozen = build_immutable_expectation_manifest(requirement="查看订单")
            save_case_state(
                CaseState(
                    case_id="case-1",
                    requirement="查看订单",
                    immutable_manifest=frozen,
                )
            )
            service = AgentService(max_workers=1)
            try:
                result = service.run_healer(
                    HealerRequest(
                        instruction="查看订单",
                        case_id="case-1",
                        immutable_manifest=build_immutable_expectation_manifest(
                            requirement="删除订单"
                        ),
                    )
                )
            finally:
                service._executor.shutdown(wait=True)

        self.assertFalse(result.success)
        self.assertIn("MANIFEST_CONFLICT", result.error or "")

    def test_standalone_healer_candidate_cannot_bypass_final_gate(self) -> None:
        manifest = build_immutable_expectation_manifest(requirement="查看订单")
        candidate = HealerRunResult(
            success=True,
            healed_code=_code("await expectPageOrPanelContains(page, ['其他']);"),
            healed_action_dsl=_dsl(
                {"action": "expect_page_or_panel_contains", "texts": ["其他"]}
            ),
            immutable_expectations_preserved=True,
        )

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("agent.service_store.CASE_STATE_DIR", Path(temp_dir) / "cases"),
            patch("agent.run_artifacts.RUNS_DIR", Path(temp_dir) / "runs"),
            patch("agent.service.run_healer_agent", new=AsyncMock(return_value=candidate)),
        ):
            service = AgentService(max_workers=1)
            try:
                result = service.run_healer(
                    HealerRequest(
                        instruction="查看订单",
                        case_id="case-standalone-healer-gate",
                        immutable_manifest=manifest,
                    )
                )
            finally:
                service._executor.shutdown(wait=True)

        self.assertFalse(result.success)
        self.assertIn("IMMUTABLE_INTENT_VALIDATION_REJECTED", result.error or "")
        self.assertEqual("", result.healed_code)

    def test_mcp_exposes_harness_policies_and_legacy_loop_is_disabled(self) -> None:
        self.assertIn(
            "unknown_failure_policy", inspect.signature(start_case_run).parameters
        )
        for function in (
            start_full_agent_run,
            start_auto_agent_run,
            start_platform_batch_auto,
        ):
            parameters = inspect.signature(function).parameters
            self.assertIn("unknown_failure_policy", parameters)
            self.assertIn("allow_full_spec_regeneration", parameters)
        self.assertIn(
            "allow_full_spec_regeneration", inspect.signature(run_healer).parameters
        )

        legacy = asyncio.run(
            run_test_agent_orchestrator(
                instruction="检查页面",
                initial_url="https://example.test",
                llm_provider=None,
                llm_model=None,
            )
        )
        self.assertFalse(legacy.success)
        self.assertIn("LEGACY_ORCHESTRATOR_DISABLED", legacy.error or "")

    def test_agent_has_no_cross_run_repair_memory_api(self) -> None:
        import agent.repair_memory as repair_memory

        self.assertFalse(hasattr(repair_memory, "retrieve_learned_repair_capabilities"))
        self.assertFalse(hasattr(repair_memory, "record_verified_repair_capability"))
        self.assertFalse(Path("agent_knowledge/verified-repair-capabilities.json").exists())


if __name__ == "__main__":
    unittest.main()
