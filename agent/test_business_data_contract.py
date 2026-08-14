from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage, ToolMessage

from agent.action_codegen import render_playwright_test
from agent.action_models import ActionPlan, ClickText, FillField, Search
from agent.business_data_contract import (
    append_derived_existing_value_evidence,
    evidence_for_field,
    field_explicitly_allows_empty,
    field_requires_existing_value,
    missing_existing_value_evidence,
    missing_existing_value_observations,
    parse_existing_value_evidence,
)
from agent.action_schema import action_plan_to_json, normalize_runtime_action_plan
from agent.generator import _align_action_plan_with_planner_contract
from agent.generator_risk import analyze_action_plan, analyze_generator_risks, blocking_findings
from agent.failure_triage import triage_runner_failure
from agent.planner import _goal_likely_needs_exploration, _planner_final_answer_instruction
from agent.planner import plan_from_site
from agent.browser_preflight import BrowserPreflightResult
from agent.case_adapter import adapt_saved_case_with_llm
from agent.runner import validate_generated_code_for_runner
from agent.runner_diagnostics import classify_runner_failure
from agent.schemas import RunnerResult, TestTask


def existing_contract(field: str, value: str) -> str:
    return (
        f'- EXISTING_VALUE field="{field}"; value="{value}"; '
        f'source="当前列表的{field}列"; evidence="fresh snapshot showing {field}={value}"'
    )


class ExistingBusinessValueContractTest(unittest.TestCase):
    def test_existing_value_is_derived_from_fresh_table_column_evidence(self) -> None:
        requirement = '在“申请单编号:”筛选项中输入已知存在的申请单编号。'
        observation = """
- table:
  - rowgroup:
    - row "申请单编号 用户姓名":
      - columnheader "申请单编号"
      - columnheader "用户姓名"
- table:
  - rowgroup:
    - row "2001206288454823937 测试用户":
      - cell "2001206288454823937"
      - cell "测试用户"
"""

        plan, derived = append_derived_existing_value_evidence(
            requirement,
            "# Planner observations",
            observation,
        )

        self.assertEqual(1, len(derived))
        self.assertEqual("2001206288454823937", derived[0].value)
        self.assertEqual([], missing_existing_value_evidence(requirement, plan))
        self.assertEqual([], missing_existing_value_observations(requirement, plan, observation))

    def test_contract_is_generic_for_number_name_id_and_code(self) -> None:
        cases = (
            ("申请单编号", "AP-20260731-001"),
            ("姓名", "张三"),
            ("用户ID", "USR-1008"),
            ("业务编码", "CODE-A9"),
        )
        for field, value in cases:
            with self.subTest(field=field):
                requirement = f'在“{field}:”筛选项中输入已知存在的{field}。'
                plan = existing_contract(field, value)
                self.assertTrue(field_requires_existing_value(requirement, field))
                self.assertEqual([], missing_existing_value_evidence(requirement, plan))
                evidence = evidence_for_field(plan, f"请输入{field}")
                self.assertIsNotNone(evidence)
                self.assertEqual(value, evidence.value if evidence else "")

        name_evidence = evidence_for_field(existing_contract("姓名", "张三"), "申请人姓名")
        self.assertEqual("张三", name_evidence.value if name_evidence else "")

    def test_missing_planner_evidence_is_reported_for_the_exact_field(self) -> None:
        requirement = '在“申请单编号:”筛选项中输入已知存在的申请单编号。'
        self.assertEqual(["申请单编号"], missing_existing_value_evidence(requirement, "# Plan\n- 查询"))
        self.assertEqual([], parse_existing_value_evidence("not a contract"))

    def test_planner_prose_is_not_accepted_without_matching_tool_observation(self) -> None:
        requirement = '在“申请单编号”中输入已知存在的申请单编号。'
        plan = existing_contract("申请单编号", "AP-HALLUCINATED")

        self.assertEqual(
            ["申请单编号"],
            missing_existing_value_observations(requirement, plan, "snapshot contains AP-REAL only"),
        )
        self.assertEqual(
            [],
            missing_existing_value_observations(requirement, plan, "table row AP-HALLUCINATED"),
        )

    def test_g013_rejects_value_env_for_existing_business_data(self) -> None:
        contract = "\n".join(
            (
                '在“申请单编号:”筛选项中输入已知存在的申请单编号。',
                existing_contract("申请单编号", "AP-001"),
            )
        )
        plan = ActionPlan(
            steps=[
                FillField(
                    action="fill_field",
                    label="申请单编号:",
                    valueEnv="TEST_APPLICATION_ID",
                )
            ]
        )

        findings = blocking_findings(analyze_action_plan(plan, contract))

        self.assertIn("G013", {finding.rule_id for finding in findings})
        self.assertTrue(any("valueEnv" in finding.evidence for finding in findings))

    def test_g013_rejects_empty_existing_values_for_multiple_field_types(self) -> None:
        for field in ("姓名", "用户ID", "业务编码"):
            with self.subTest(field=field):
                plan = ActionPlan(steps=[FillField(action="fill_field", label=field, value="")])
                findings = analyze_action_plan(plan, f'在“{field}”中输入已有的{field}。')
                self.assertIn("G013", {finding.rule_id for finding in blocking_findings(findings)})

    def test_credential_like_business_filter_is_not_mistaken_for_login(self) -> None:
        requirement = '在“联系人手机号”筛选项中输入已有的联系人手机号。'
        plan = ActionPlan(
            steps=[
                FillField(
                    action="fill_field",
                    label="联系人手机号",
                    valueEnv="TEST_PHONE",
                )
            ]
        )

        findings = blocking_findings(analyze_action_plan(plan, requirement))

        self.assertIn("G013", {finding.rule_id for finding in findings})

    def test_planner_evidence_overrides_generator_env_guess_and_adds_result_oracle(self) -> None:
        contract = "\n".join(
            (
                '在“申请单编号”筛选项中输入已知存在的申请单编号，然后点击查询。',
                existing_contract("申请单编号", "AP-20260731-001"),
            )
        )
        raw = ActionPlan(
            steps=[
                FillField(
                    action="fill_field",
                    label="申请单编号",
                    valueEnv="TEST_APPLICATION_ID",
                ),
                ClickText(action="click_text", text="查询"),
            ]
        )

        normalized = _align_action_plan_with_planner_contract(contract, raw)

        self.assertEqual(1, len(normalized.steps))
        search = normalized.steps[0]
        self.assertIsInstance(search, Search)
        self.assertEqual("AP-20260731-001", search.value)
        self.assertEqual("planner-observed", search.value_source)
        self.assertEqual("AP-20260731-001", search.expected_result)
        code = render_playwright_test(
            TestTask(instruction=contract, initial_url="https://example.test", llm_provider="fake", llm_model="fake"),
            normalized,
        )
        self.assertIn('value: "AP-20260731-001"', code)
        self.assertIn('expectedResult: "AP-20260731-001"', code)
        self.assertNotIn("TEST_APPLICATION_ID", code)
        self.assertNotIn(
            "G013",
            {finding.rule_id for finding in blocking_findings(analyze_generator_risks(normalized, code, contract))},
        )

        persisted = normalize_runtime_action_plan(
            ActionPlan(
                steps=[
                    search,
                    ClickText(action="click_text", text="查询"),
                ]
            )
        )
        self.assertEqual(1, len(persisted.steps))
        self.assertIsInstance(persisted.steps[0], Search)

    def test_explicit_empty_value_is_allowed_and_verified(self) -> None:
        requirement = '在“申请单编号”筛选项中输入空值并确认字段为空。'
        raw = ActionPlan(
            steps=[FillField(action="fill_field", label="申请单编号", value="")]
        )

        normalized = _align_action_plan_with_planner_contract(requirement, raw)
        step = normalized.steps[0]

        self.assertTrue(field_explicitly_allows_empty(requirement, "申请单编号"))
        self.assertTrue(step.allow_empty)
        self.assertIn('"allowEmpty": true', action_plan_to_json(normalized))
        self.assertNotIn(
            "G013",
            {finding.rule_id for finding in blocking_findings(analyze_action_plan(normalized, requirement))},
        )
        code = render_playwright_test(
            TestTask(instruction=requirement, initial_url="https://example.test", llm_provider="fake", llm_model="fake"),
            normalized,
        )
        self.assertIn('fill("")', code)
        self.assertIn('toHaveValue("")', code)

    def test_explicit_empty_login_like_field_does_not_rehydrate_runtime_credentials(self) -> None:
        requirement = '清空“用户名”字段并确认输入框为空。'
        normalized = _align_action_plan_with_planner_contract(
            requirement,
            ActionPlan(
                steps=[
                    FillField(
                        action="fill_field",
                        label="用户名",
                        valueEnv="TEST_USERNAME",
                    )
                ]
            ),
        )
        code = render_playwright_test(
            TestTask(instruction=requirement, initial_url="https://example.test", llm_provider="fake", llm_model="fake"),
            normalized,
        )

        self.assertTrue(normalized.steps[0].allow_empty)
        self.assertIn('fill("")', code)
        self.assertNotIn("TEST_USERNAME", code)

    def test_mixed_empty_and_existing_fields_only_restricts_the_existing_field(self) -> None:
        requirement = '在“姓名”中输入空值，并在“用户ID”中输入已有的用户ID。'
        plan = ActionPlan(
            steps=[
                FillField(action="fill_field", label="姓名", value=""),
                FillField(action="fill_field", label="用户ID", value=""),
            ]
        )

        findings = [item for item in analyze_action_plan(plan, requirement) if item.rule_id == "G013"]

        self.assertEqual(1, len(findings))
        self.assertIn("用户ID", findings[0].evidence)
        self.assertNotIn("field='姓名'", findings[0].evidence)

        compact_requirement = '“姓名”为空且“用户ID”输入已有的用户ID。'
        compact_findings = [
            item for item in analyze_action_plan(plan, compact_requirement) if item.rule_id == "G013"
        ]
        self.assertEqual(1, len(compact_findings))
        self.assertIn("用户ID", compact_findings[0].evidence)

    def test_runner_rejects_legacy_business_env_empty_fallback(self) -> None:
        code = """import { test, expect } from '@playwright/test';
import { dismissObstructiveOverlays } from '../helpers';
test('existing application', async ({ page }) => {
  const field = page.getByLabel('申请单编号');
  await field.fill(process.env.TEST_APPLICATION_ID || '');
  await expect(field).toHaveValue(process.env.TEST_APPLICATION_ID || '');
});
"""

        error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context='在“申请单编号”中输入已知存在的申请单编号。',
        )

        self.assertIn("G013", error or "")
        self.assertIn("TEST_DATA_REQUIRED", error or "")

    def test_runner_rejects_fill_only_pass_for_existing_value(self) -> None:
        code = """import { test } from '@playwright/test';
import { dismissObstructiveOverlays } from '../helpers';
test('existing application', async ({ page }) => {
  await page.getByLabel('申请单编号').fill('AP-001');
});
"""

        error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context='在“申请单编号”中输入已知存在的申请单编号。',
        )

        self.assertIn("G013", error or "")
        self.assertIn("toHaveValue", error or "")

    def test_runner_rejects_filter_that_only_checks_the_input_value(self) -> None:
        code = """import { test, expect } from '@playwright/test';
import { dismissObstructiveOverlays } from '../helpers';
test('existing application filter', async ({ page }) => {
  const field = page.getByLabel('申请单编号');
  await field.fill('AP-001');
  await expect(field).toHaveValue('AP-001');
  await expect(page.locator('body')).toBeVisible();
});
"""

        error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context='在“申请单编号”筛选项中输入已知存在的申请单编号。',
        )

        self.assertIn("G013", error or "")
        self.assertIn("expectedResult", error or "")

    def test_runner_keeps_runtime_login_credentials_allowed(self) -> None:
        code = """import { test, expect } from '@playwright/test';
import { dismissObstructiveOverlays } from '../helpers';
test('login', async ({ page }) => {
  const field = page.getByLabel('用户名');
  await field.fill(process.env.TEST_USERNAME || '');
  await expect(field).toHaveValue(process.env.TEST_USERNAME || '');
});
"""

        error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context='登录时在“用户名”中输入已知存在的测试用户名。',
        )

        self.assertIsNone(error)

    def test_g013_is_planner_owned_and_generator_is_only_the_compile_stage(self) -> None:
        error = (
            "Generator high-risk locator checks rejected the artifact: "
            "G013: existing-business-value field has no Planner evidence. TEST_DATA_REQUIRED"
        )
        diagnostic = classify_runner_failure(error)[0]
        triage = triage_runner_failure(
            RunnerResult(success=False, error=error, failureDiagnostics=[diagnostic]),
        )

        self.assertEqual("BUSINESS_CONTEXT_MISSING", diagnostic.failure_type)
        self.assertEqual("business_test_data_discovery", triage.category)
        self.assertEqual("planner", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)
        self.assertFalse(triage.healer_allowed)

    def test_planner_contract_forces_live_exploration_and_canonical_evidence(self) -> None:
        task = TestTask(
            instruction='在“用户ID”中输入已有的用户ID。',
            initial_url="https://example.test",
            llm_provider="fake",
            llm_model="fake",
        )
        self.assertTrue(_goal_likely_needs_exploration(task))
        final_instruction = _planner_final_answer_instruction(task)
        self.assertIn("EXISTING_VALUE", final_instruction)
        self.assertIn("TEST_DATA_REQUIRED", final_instruction)


class PlannerExistingValueLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_planner_reexplores_once_until_existing_value_evidence_is_present(self) -> None:
        calls: list[str] = []

        class FakeGraph:
            async def ainvoke(self, state: dict, config: dict) -> dict:
                calls.append(state["messages"][-1].content)
                plan = "# Test Goal\n\n查询申请单。"
                messages = list(state["messages"])
                if len(calls) == 2:
                    plan += "\n\n" + existing_contract("申请单编号", "AP-RETRY-001")
                    messages.append(
                        ToolMessage(
                            content="fresh table snapshot: 申请单编号 AP-RETRY-001",
                            tool_call_id="snapshot-existing-value",
                        )
                    )
                return {
                    "messages": [*messages, AIMessage(content=plan)],
                    "steps": [f"Planner pass {len(calls)}"],
                }

        with (
            patch(
                "agent.planner.run_browser_preflight",
                return_value=BrowserPreflightResult(snapshot_text="application list"),
            ),
            patch("agent.graph._build_graph", return_value=FakeGraph()),
        ):
            result = await plan_from_site(
                task=TestTask(
                    instruction='在“申请单编号”筛选项中输入已知存在的申请单编号。',
                    initial_url="https://example.test",
                    llm_provider="fake",
                    llm_model="fake",
                ),
                mcp=SimpleNamespace(tools=[], connected=True, tool_names=[]),
                provider_id="fake",
                model_name="fake",
                explorer_enabled=True,
            )

        self.assertTrue(result.success)
        self.assertEqual(2, len(calls))
        self.assertIn("EXISTING_VALUE", result.plan_markdown)
        self.assertIn("Continue from the browser's current live state", calls[1])

    async def test_planner_stops_with_test_data_required_after_focused_retry_has_no_value(self) -> None:
        calls = 0

        class FakeGraph:
            async def ainvoke(self, state: dict, config: dict) -> dict:
                nonlocal calls
                calls += 1
                return {
                    "messages": [*state["messages"], AIMessage(content="# Test Goal\n\nNo visible records.")],
                    "steps": [f"Planner pass {calls}"],
                }

        with (
            patch(
                "agent.planner.run_browser_preflight",
                return_value=BrowserPreflightResult(snapshot_text="empty application list"),
            ),
            patch("agent.graph._build_graph", return_value=FakeGraph()),
        ):
            result = await plan_from_site(
                task=TestTask(
                    instruction='在“申请单编号”筛选项中输入已知存在的申请单编号。',
                    initial_url="https://example.test",
                    llm_provider="fake",
                    llm_model="fake",
                ),
                mcp=SimpleNamespace(tools=[], connected=True, tool_names=[]),
                provider_id="fake",
                model_name="fake",
                explorer_enabled=True,
            )

        self.assertFalse(result.success)
        self.assertEqual(2, calls)
        self.assertEqual("", result.plan_markdown)
        self.assertIn("TEST_DATA_REQUIRED", result.error or "")


class CaseAdapterExistingValueTest(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_defers_new_existing_value_requirement_to_planner(self) -> None:
        result = await adapt_saved_case_with_llm(
            task=TestTask(
                instruction='在“用户ID”中输入已有的用户ID。',
                initial_url="https://example.test",
                llm_provider="fake",
                llm_model="fake",
            ),
            source_instruction="打开用户列表。",
            source_plan_markdown="# Plan\n\nOpen user list.",
            source_generated_code="",
            provider_id="fake",
            model_name="fake",
        )

        self.assertFalse(result.success)
        self.assertIn("TEST_DATA_REQUIRED", result.error or "")
        self.assertIn("Planner", " ".join(result.steps))


if __name__ == "__main__":
    unittest.main()
