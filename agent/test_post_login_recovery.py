from __future__ import annotations

import asyncio
import unittest
import json
from unittest.mock import patch

from agent.healer import _intended_post_login_choice, _targeted_repair_warnings, heal_generated_test
from agent.post_login_contract import post_login_intermediate_failure
from agent.search_contract import recovery_requires_interaction_progress
from agent.action_schema import parse_action_plan_json
from agent.service import _auth_neutral_route_tail, _generator_recovery_plan
from agent.schemas import TestTask


FAILURE_CONTEXT = r"""
Error: expect(page).not.toHaveURL(expected) failed
Expected pattern: not /#\/login|\/login/i
Received string: https://portal.example.test/#/login
Page snapshot:
- text: 请选择门户
- text: 运营门户
- text: 政务门户
- text: 指挥中心
"""


class PostLoginRecoveryTests(unittest.TestCase):
    def test_post_login_intermediate_failure_requires_interaction_progress(self) -> None:
        self.assertTrue(post_login_intermediate_failure(FAILURE_CONTEXT))
        self.assertTrue(recovery_requires_interaction_progress("post_login_intermediate_state"))

    def test_business_action_on_visible_portal_prompt_is_an_intermediate_failure(self) -> None:
        context = """
Error: no unique high-confidence search field candidate was found
at searchAndSelectResult (M:/repo/tests/helpers/searchSelection.ts:21:3)
Page snapshot:
- generic "请选择门户"
- generic "运营门户"
- generic "政务门户"
"""
        self.assertTrue(post_login_intermediate_failure(context))

    def test_generator_recovery_override_requires_destination_click_before_url(self) -> None:
        recovered = _generator_recovery_plan(
            "# Plan\n\n- login_with_fields",
            "post_login_intermediate_state",
            FAILURE_CONTEXT,
        )

        self.assertIn("Select the intended visible destination", recovered)
        self.assertIn("before any URL", recovered)

    def test_healer_rejects_same_login_url_gate_after_chooser_evidence(self) -> None:
        code = r"""
await loginWithFields(page, { username: process.env.TEST_USERNAME, password: process.env.TEST_PASSWORD });
await expect(page).not.toHaveURL(/\/login/i);
"""
        warnings = _targeted_repair_warnings(code, FAILURE_CONTEXT)

        self.assertTrue(any("destination click" in warning for warning in warnings))

    def test_auth_neutral_tail_keeps_portal_navigation_but_removes_old_login_strategy(self) -> None:
        stored = json.dumps(
            {
                "steps": [
                    {"action": "click_text", "text": "手机号登录"},
                    {"action": "fill_field", "label": "手机号", "value": "<old-phone>"},
                    {"action": "fill_field", "label": "短信验证码", "value": "<old-code>"},
                    {"action": "click_text", "text": "登录"},
                    {"action": "expect_text_visible", "text": "请选择门户"},
                    {"action": "click_text", "text": "政务门户"},
                ]
            },
            ensure_ascii=False,
        )

        tail = parse_action_plan_json(_auth_neutral_route_tail(stored))

        self.assertEqual(
            ["expect_text_visible", "click_text"],
            [step.action for step in tail.steps],
        )
        self.assertEqual("政务门户", tail.steps[-1].text)

    def test_healer_deterministically_inserts_intended_visible_portal_before_url_gate(self) -> None:
        code = r"""
import { test, expect } from '@playwright/test';
import { loginWithFields } from '../helpers';

test('portal', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
  });
  await expect(activePage).not.toHaveURL(/\/login/i);
  await expect(activePage.locator('body')).toBeVisible();
});
""".strip()
        action_dsl = json.dumps(
            {
                "steps": [
                    {
                        "action": "login_with_fields",
                        "usernameEnv": "TEST_USERNAME",
                        "passwordEnv": "TEST_PASSWORD",
                    },
                    {"action": "click_text", "text": "政务门户"},
                ]
            },
            ensure_ascii=False,
        )

        with patch("agent.graph._create_model", side_effect=AssertionError("model should not be called")):
            result = asyncio.run(
                heal_generated_test(
                    task=TestTask(
                        instruction="登录后选择政务门户并打开订单管理。",
                        initial_url="https://portal.example.test",
                        llm_provider="openai",
                        llm_model="test-model",
                    ),
                    approved_plan="# Plan\n\n- login_with_fields\n- click_text 政务门户",
                    action_dsl=action_dsl,
                    generated_code=code,
                    failure_context=FAILURE_CONTEXT,
                    provider_id="openai",
                    model_name="test-model",
                )
            )

        self.assertTrue(result.success)
        self.assertIn("政务门户", result.healed_code)
        click_index = result.healed_code.index("clickTextAndMaybeSwitchPage(activePage, \"政务门户\")")
        url_gate_index = result.healed_code.index("not.toHaveURL")
        self.assertLess(click_index, url_gate_index)

    def test_healer_never_guesses_between_visible_destinations_without_intent_evidence(self) -> None:
        choice = _intended_post_login_choice(
            task=TestTask(
                instruction="登录后继续测试。",
                initial_url="https://portal.example.test",
                llm_provider="openai",
                llm_model="test-model",
            ),
            approved_plan="# Plan\n\n- login_with_fields",
            action_dsl=json.dumps(
                {
                    "steps": [
                        {
                            "action": "login_with_fields",
                            "usernameEnv": "TEST_USERNAME",
                            "passwordEnv": "TEST_PASSWORD",
                        }
                    ]
                }
            ),
            failure_context=FAILURE_CONTEXT,
        )

        self.assertEqual("", choice)

    def test_healer_rerenders_execution_guard_and_replays_original_search_action(self) -> None:
        code = r"""
import { test, expect } from '@playwright/test';
import { loginWithFields, searchAndSelectResult } from '../helpers';

test('portal search', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
  });
  activePage = await searchAndSelectResult(activePage, {
    label: '输入关键字进行搜索',
    value: '乡村文旅',
    resultText: '乡村文旅',
  });
  await expect(activePage.locator('body')).toBeVisible();
});
""".strip()
        action_dsl = json.dumps(
            {
                "steps": [
                    {
                        "action": "login_with_fields",
                        "usernameEnv": "TEST_USERNAME",
                        "passwordEnv": "TEST_PASSWORD",
                    },
                    {"action": "click_text", "text": "政务门户"},
                    {
                        "action": "search_and_select",
                        "label": "输入关键字进行搜索",
                        "value": "乡村文旅",
                        "resultText": "乡村文旅",
                    },
                ]
            },
            ensure_ascii=False,
        )
        failure_payload = {
            "failure_type": "PORTAL_SELECTION_REQUIRED",
            "failure_stage": "searchAndSelectResult",
            "message": "business action ran while 请选择门户 was visible",
            "current_url": "https://portal.example.test/#/login",
            "page_title": "数字乡村平台 - 登录",
        }
        failure_context = (
            "AGENT_RUNNER_DIAGNOSTIC:"
            + json.dumps(failure_payload, ensure_ascii=False)
            + "\nPage snapshot:\n- generic \"请选择门户\"\n- generic \"政务门户\""
        )

        with patch("agent.graph._create_model", side_effect=AssertionError("model should not be called")):
            result = asyncio.run(
                heal_generated_test(
                    task=TestTask(
                        instruction="登录后进入目标门户，搜索乡村文旅。",
                        initial_url="https://portal.example.test",
                        llm_provider="openai",
                        llm_model="test-model",
                    ),
                    approved_plan="# Plan\n\n- 登录后选择政务门户\n- 搜索乡村文旅",
                    action_dsl=action_dsl,
                    generated_code=code,
                    failure_context=failure_context,
                    provider_id="openai",
                    model_name="test-model",
                )
            )

        self.assertTrue(result.success)
        self.assertEqual("dsl_parameters", result.repair_layer)
        self.assertIn("ensureExecutionContext", result.healed_code)
        self.assertIn('portalName: "政务门户"', result.healed_code)
        self.assertIn("searchAndSelectResult", result.healed_code)
        self.assertNotIn("getByRole('textbox').first()", result.healed_code)


if __name__ == "__main__":
    unittest.main()
