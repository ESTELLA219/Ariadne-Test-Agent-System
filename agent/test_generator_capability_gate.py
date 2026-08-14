from pathlib import Path
import unittest
from unittest.mock import patch

from agent.action_schema import parse_action_plan_json
from agent.action_codegen import render_playwright_test
from agent.action_models import LoginWithFields
from agent.generator import _align_action_plan_with_planner_contract, _enforce_instruction_scope, compose_action_plan_with_setup
from agent.generator import _capability_advisory_notes
from agent.runner import (
    _runtime_credentials_from_instruction,
    _runtime_credentials_for_runner,
    normalize_generated_code_for_runner,
    runtime_credentials_from_action_dsl,
    validate_generated_code_for_runner,
    validate_generated_code_syntax_for_runner,
)
from agent.schemas import TestTask


class GeneratorCapabilityGateTests(unittest.TestCase):
    def test_login_helper_does_not_default_test_captcha_for_sms_login(self) -> None:
        helper_source = Path(__file__).resolve().parents[1].joinpath("tests", "helpers", "login.ts").read_text(
            encoding="utf-8"
        )

        self.assertIn("securityOnlyLogin ? undefined : process.env.TEST_CAPTCHA", helper_source)
        self.assertNotIn("const captcha = options.captcha ?? process.env.TEST_CAPTCHA;", helper_source)

    def test_observation_only_goal_removes_invented_interactions_and_dynamic_assertions(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "expect_text_visible", "text": "\u767e\u5ea6\u70ed\u641c"},
                {"action": "fill_field", "label": "\u8bf7\u8f93\u5165\u641c\u7d22\u5173\u952e\u8bcd", "value": "\u6d4b\u8bd5"},
                {"action": "take_evidence_screenshot", "name": "baidu-home.png"}
              ]
            }
            """
        )
        task = TestTask(
            instruction="\u8bbf\u95ee\u76ee\u6807\u5730\u5740 https://www.baidu.com\uff0c\u786e\u8ba4\u767e\u5ea6\u9996\u9875\u6210\u529f\u52a0\u8f7d\u5e76\u5904\u4e8e\u53ef\u4ea4\u4e92\u72b6\u6001\u3002",
            initial_url="https://www.baidu.com",
            llm_provider="openai",
            llm_model="test",
        )

        scoped = _enforce_instruction_scope(task, action_plan)
        code = render_playwright_test(task, scoped)

        self.assertEqual(
            ["expect_url_contains", "expect_page_interactive", "take_evidence_screenshot"],
            [step.action for step in scoped.steps],
        )
        self.assertNotIn("\u767e\u5ea6\u70ed\u641c", code)
        self.assertNotIn(".fill(", code)
        self.assertIn("document.readyState", code)
        self.assertIn("button:visible", code)
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))
        self.assertIn("Contract normalizer removed unrequested", scoped.notes[-1])

    def test_observation_only_goal_treats_login_page_as_redirect_state_not_login_request(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "search", "label": "\u5f53\u524d\u9875\u9762\u53ef\u89c1\u641c\u7d22\u6587\u672c\u6846", "value": "\u6d4b\u8bd5"},
                {"action": "fill_field", "label": "\u8bf7\u8f93\u5165\u5bc6\u7801", "value": "\u4e0d\u5e94\u586b\u5199"},
                {"action": "login_with_fields"},
                {"action": "expect_text_visible", "text": "\u53a6\u95e8\u533b\u5b66\u9662\u533b\u5b66\u4e13\u4e1a\u600e\u4e48\u9009"}
              ]
            }
            """
        )
        task = TestTask(
            instruction=(
                "\u8bbf\u95ee\u76ee\u6807\u5730\u5740 https://www.baidu.com\uff0c\u786e\u8ba4\u9996\u9875\u6216\u4e1a\u52a1\u5165\u53e3\u9875\u6210\u529f\u52a0\u8f7d\u5e76\u53ef\u4ea4\u4e92\uff1b"
                "\u5982\u5b9e\u9645\u73af\u5883\u4f1a\u4ece\u8be5\u5730\u5740\u8df3\u8f6c\u5230\u4e1a\u52a1\u767b\u5f55\u9875\uff0c\u5219\u8bb0\u5f55\u8df3\u8f6c\u540e\u7684\u53ef\u89c1\u72b6\u6001\u3002"
            ),
            initial_url="https://www.baidu.com",
            llm_provider="openai",
            llm_model="test",
        )

        scoped = _enforce_instruction_scope(task, action_plan)
        code = render_playwright_test(task, scoped)

        self.assertEqual(
            ["expect_url_contains", "expect_page_interactive"],
            [step.action for step in scoped.steps],
        )
        self.assertNotIn("await searchByLabel", code)
        self.assertNotIn(".fill(", code)
        self.assertNotIn("await loginWithFields", code)
        self.assertNotIn("\u53a6\u95e8\u533b\u5b66\u9662\u533b\u5b66\u4e13\u4e1a\u600e\u4e48\u9009", code)
        self.assertIn("document.readyState", code)
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))

    def test_explicit_interaction_on_login_page_is_not_observation_only(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"fill_field","label":"\u5bc6\u7801","value":"\u6d4b\u8bd5"}]}'
        )
        task = TestTask(
            instruction="\u6253\u5f00\u767b\u5f55\u9875\u9762\u540e\u8f93\u5165\u5bc6\u7801\u3002",
            initial_url="https://example.com/login",
            llm_provider="openai",
            llm_model="test",
        )

        self.assertIs(action_plan, _enforce_instruction_scope(task, action_plan))

    def test_explicit_search_goal_keeps_requested_interaction_scope(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"search","label":"\u5173\u952e\u8bcd","value":"\u6d4b\u8bd5"}]}'
        )
        task = TestTask(
            instruction="\u6253\u5f00\u767e\u5ea6\u9996\u9875\uff0c\u641c\u7d22\u6d4b\u8bd5\u3002",
            initial_url="https://www.baidu.com",
            llm_provider="openai",
            llm_model="test",
        )

        self.assertIs(action_plan, _enforce_instruction_scope(task, action_plan))

    def test_generated_spec_sets_portable_test_timeout(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"expect_page_interactive"}]}'
        )
        task = TestTask(
            instruction="Open the target page.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, action_plan)

        self.assertIn(
            "test.setTimeout(Number(process.env.PLAYWRIGHT_TEST_TIMEOUT_MS || 120000));",
            code,
        )
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))

    def test_capability_findings_are_advisory_not_blocking(self) -> None:
        plan = """
## 4. Generator-Compatible Action Outline
- Pick a date from a datepicker.
- Drag a card into a canvas target.
- Upload a file.
- Continue through Shadow DOM and MFA.

## 7. Automation Capability Gaps
- datepicker, drag_drop, canvas_visual, shadow_dom, file_transfer, captcha_mfa
"""

        notes = _capability_advisory_notes(plan)

        self.assertTrue(notes)
        self.assertIn("advisory only", notes[0])
        self.assertNotIn("blocked Generator", "\n".join(notes))

    def test_compose_action_plan_with_setup_prepends_verified_route(self) -> None:
        setup = """
        {
          "steps": [
            {"action": "login_with_fields"},
            {"action": "click_text", "text": "Government Portal"}
          ]
        }
        """
        case_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "click_sidebar_item", "text": "Reports"},
                {"action": "expect_text_visible", "text": "Reports"}
              ]
            }
            """
        )

        composed = compose_action_plan_with_setup(setup, case_plan)

        self.assertEqual(
            ["login_with_fields", "click_text", "click_sidebar_item", "expect_text_visible"],
            [step.action for step in composed.steps],
        )
        self.assertIn("Composed verified setup route", composed.notes[-1])

    def test_compose_action_plan_removes_repeated_leading_login_from_case_tail(self) -> None:
        setup = """
        {
          "steps": [
            {"action": "login_with_fields"},
            {"action": "expect_any_text_visible", "texts": ["Select workspace"]}
          ]
        }
        """
        case_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "expect_url_contains", "text": "example.test"},
                {"action": "login_with_fields"},
                {"action": "expect_page_or_panel_contains", "texts": ["Select workspace", "Orchid"]},
                {"action": "click_text", "text": "Orchid"}
              ]
            }
            """
        )

        composed = compose_action_plan_with_setup(setup, case_plan)

        self.assertEqual(1, sum(isinstance(step, LoginWithFields) for step in composed.steps))
        self.assertEqual(
            ["login_with_fields", "expect_any_text_visible", "expect_page_or_panel_contains", "click_text"],
            [step.action for step in composed.steps],
        )
        self.assertIn("repeated leading authentication prefix", "\n".join(composed.notes))

    def test_compose_action_plan_preserves_later_explicit_reauthentication(self) -> None:
        setup = '{"steps":[{"action":"login_with_fields"}]}'
        case_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "click_text", "text": "Expire session"},
                {"action": "login_with_fields"},
                {"action": "expect_text_visible", "text": "Ready"}
              ]
            }
            """
        )

        composed = compose_action_plan_with_setup(setup, case_plan)

        self.assertEqual(2, sum(isinstance(step, LoginWithFields) for step in composed.steps))

    def test_compose_action_plan_skips_account_password_setup_for_phone_sms_contract(self) -> None:
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD"},
            {"action": "click_text", "text": "Government Portal"}
          ]
        }
        """
        case_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "username": "13800000000", "smsCode": "123456"},
                {"action": "click_text", "text": "\\u653f\\u52a1\\u95e8\\u6237"}
              ]
            }
            """
        )

        composed = compose_action_plan_with_setup(
            setup,
            case_plan,
            contract_text="\u767b\u5f55\u4fe1\u606f\uff08\u624b\u673a\u53f7\u767b\u5f55\uff09\uff1a\u624b\u673a\u53f7\uff1a13800000000\uff0c\u9a8c\u8bc1\u7801\uff1a123456",
        )

        self.assertEqual(["login_with_fields", "click_text"], [step.action for step in composed.steps])
        login_step = composed.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))
        self.assertNotIn("Government Portal", [getattr(step, "text", "") for step in composed.steps])
        self.assertIn("Skipped incompatible setup Action DSL", composed.notes[-1])

    def test_login_captcha_env_token_is_rendered_as_env_reference(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "captcha": "${TEST_CAPTCHA}"}
              ]
            }
            """
        )
        normalized = _align_action_plan_with_planner_contract(
            """
            ## Generator-Compatible Action Outline
            - login_with_fields using TEST_USERNAME, TEST_PASSWORD, and TEST_CAPTCHA.
            """,
            action_plan,
        )
        task = TestTask(
            instruction="Log in with runtime captcha.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        code = render_playwright_test(task, normalized)

        self.assertIn("captcha: process.env.TEST_CAPTCHA || ''", code)
        self.assertNotIn('captcha: "${TEST_CAPTCHA}"', code)

    def test_action_codegen_normalizes_legacy_captcha_env_token_without_generator(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "captcha": "${TEST_CAPTCHA}"}
              ]
            }
            """
        )
        task = TestTask(
            instruction="Log in with runtime captcha.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, action_plan)

        self.assertIn("captcha: process.env.TEST_CAPTCHA || ''", code)
        self.assertNotIn('captcha: "${TEST_CAPTCHA}"', code)

    def test_select_option_action_renders_dropdown_helper(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "select_option", "label": "景点", "option": "花海世界"}
              ]
            }
            """
        )
        task = TestTask(
            instruction="Select a scenic spot.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test-model",
        )

        code = render_playwright_test(task, action_plan)

        self.assertIn("selectOptionByLabel", code)
        self.assertIn('label: "景点"', code)
        self.assertIn('option: "花海世界"', code)
        self.assertNotIn('clickTextAndMaybeSwitchPage(activePage, "景点")', code)

    def test_search_normalizer_replaces_generic_search_text_click(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "fill_field", "label": "Search", "value": "Rural tourism"},
                {"action": "click_text", "text": "Search"},
                {"action": "click_text", "text": "Rural tourism"}
              ]
            }
            """
        )
        normalized = _align_action_plan_with_planner_contract(
            "## Generator-Compatible Action Outline\n- Search the product entry and open it.",
            action_plan,
        )
        task = TestTask(
            instruction="Search and open rural tourism.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, normalized)

        self.assertEqual(["search_and_select"], [step.action for step in normalized.steps])
        self.assertIn("searchAndSelectResult", code)
        self.assertIn('label: "Search"', code)
        self.assertNotIn('clickTextAndMaybeSwitchPage(activePage, "Search")', code)
        self.assertIn("search/search_and_select", "\n".join(normalized.notes))
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))

    def test_action_codegen_renders_redacted_login_value_as_env_reference(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "username": "<redacted>", "usernameEnv": "TEST_USERNAME", "smsCode": "123456"}
              ]
            }
            """
        )
        task = TestTask(
            instruction="手机号登录并进入系统。",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, action_plan)

        self.assertNotIn("<redacted>", code)
        self.assertIn("username: process.env.TEST_USERNAME || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("123456", code)
        self.assertIsNone(validate_generated_code_for_runner(code, check_runtime_env=False))

    def test_page_or_panel_assertion_renders_shared_helper(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {
                  "action": "expect_page_or_panel_contains",
                  "texts": ["订单基本信息", "已退款"],
                  "timeout": 30000
                }
              ]
            }
            """
        )
        task = TestTask(
            instruction="Verify refunded order detail.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, action_plan)

        self.assertIn("expectPageOrPanelContains", code)
        self.assertIn('"订单基本信息"', code)
        self.assertIn('"已退款"', code)

    def test_runner_normalizes_legacy_modal_only_detail_assertion(self) -> None:
        code = """
        import { test, expect } from '@playwright/test';
        import {
          clickTableRowAction,
        } from '../helpers';

        test('legacy detail panel', async ({ page }) => {
          let activePage = page;

          // 详情可能是弹窗，也可能是抽屉。只在详情区域内校验退款状态。
          const detailPanel = activePage
            .locator(".el-dialog:visible, .el-drawer:visible, [role='dialog']:visible")
            .last();

          await expect(detailPanel).toBeVisible({ timeout: 15000 });

          await expect(detailPanel).toContainText(/订单基本信息|订单详情|详情|订单信息/, {
            timeout: 15000,
          });

          await expect(detailPanel).toContainText(/已退款|退款成功|已退票|已退/, {
            timeout: 30000,
          });
        });
        """

        normalized = normalize_generated_code_for_runner(code)

        self.assertIn("expectPageOrPanelContains", normalized)
        self.assertIn("expectPageOrPanelContains,", normalized)
        self.assertNotIn("const detailPanel", normalized)
        self.assertNotIn("toContainText(/订单基本信息", normalized)

    def test_runner_normalizes_legacy_generated_code_before_execution(self) -> None:
        code = """
        await loginWithFields(activePage, {
          username: process.env.TEST_USERNAME || '',
          password: process.env.TEST_PASSWORD || '',
          captcha: "${TEST_CAPTCHA}",
        });
        """

        normalized = normalize_generated_code_for_runner(code)

        self.assertIn("captcha: process.env.TEST_CAPTCHA || ''", normalized)
        self.assertNotIn('captcha: "${TEST_CAPTCHA}"', normalized)

    def test_runner_migrates_legacy_text_click_helper_to_shared_helper(self) -> None:
        code = """
        import { test } from '@playwright/test';
        import { dismissObstructiveOverlays } from '../helpers';

        test('legacy text click', async ({ page }) => {
          let activePage = page;
          activePage = await clickVisibleTextMaybeSwitchPage(activePage, '产品入口');
        });
        """

        normalized = normalize_generated_code_for_runner(code)

        self.assertNotIn("clickVisibleTextMaybeSwitchPage", normalized)
        self.assertIn("clickTextAndMaybeSwitchPage(activePage, '产品入口')", normalized)
        self.assertIn("clickTextAndMaybeSwitchPage,", normalized)

    def test_runner_narrows_placeholder_locator_to_editable_control(self) -> None:
        code = """
        import { test, expect } from '@playwright/test';
        import { dismissObstructiveOverlays } from '../helpers';

        test('login form', async ({ page }) => {
          const activePage = page;
          const passwordInput = activePage.getByPlaceholder('请输入密码');
          await expect(passwordInput).toBeVisible({ timeout: 10000 });
          await passwordInput.fill(process.env.TEST_PASSWORD || '');
        });
        """

        normalized = normalize_generated_code_for_runner(code)

        expected = (
            "activePage.getByPlaceholder('请输入密码')"
            ".and(activePage.locator('input, textarea')).first()"
        )
        self.assertEqual(1, normalized.count(expected))
        self.assertNotIn("const passwordInput = activePage.getByPlaceholder('请输入密码');", normalized)

    def test_runner_rejects_captcha_blocker_when_fixed_code_is_available(self) -> None:
        code = """
        import { test } from '@playwright/test';
        import { takeEvidenceScreenshot } from '../helpers';

        test('captcha_mfa blocker - captcha required', async ({ page }) => {
          test.info().annotations.push({ type: 'captcha_mfa', description: 'cannot continue' });
          await takeEvidenceScreenshot(page, 'captcha-blocker.png');
        });
        """

        error = validate_generated_code_for_runner(
            code,
            runtime_env={"TEST_CAPTCHA": "fixed-code"},
        )

        self.assertIsNotNone(error)
        self.assertIn("blocker-only captcha/MFA observation", error)
        self.assertIn("TEST_CAPTCHA", error)
        with patch.dict(
            "os.environ",
            {
                "TEST_CAPTCHA": "",
                "TEST_SMS_CODE": "",
                "TEST_OTP": "",
                "TEST_MFA_CODE": "",
            },
        ):
            self.assertIsNone(validate_generated_code_for_runner(code, runtime_env={}))

    def test_shared_text_click_helper_resolves_a_unique_visible_candidate(self) -> None:
        helper_source = Path(__file__).resolve().parents[1].joinpath("tests", "helpers", "interaction.ts").read_text(
            encoding="utf-8"
        )

        self.assertIn("resolveLocator(", helper_source)
        self.assertIn("click_text_and_maybe_switch_page", helper_source)
        self.assertIn("use_more_specific_helper_role_scope_or_testid", helper_source)
        self.assertIn("ancestor-or-self", helper_source)

    def test_runner_normalizes_legacy_print_evaluate_block(self) -> None:
        code = """
        import { test, expect } from '@playwright/test';
        import {
          dismissObstructiveOverlays,
          clickTextAndMaybeSwitchPage,
        } from '../helpers';

        test('legacy print', async ({ page }) => {
          let activePage = page;
          const appPage = activePage;
          const browserContext = activePage.context();

          await browserContext.addInitScript(() => {
            Object.defineProperty(window, "print", {
              configurable: true,
              value: () => {
                (window as Window & { __printCalled?: boolean }).__printCalled = true;
              },
            });
          });

          await activePage.evaluate(() => {
            Object.defineProperty(window, "print", {
              configurable: true,
              value: () => {
                (window as Window & { __printCalled?: boolean }).__printCalled = true;
              },
            });
          });

          const pagesBeforePrinting = new Set(browserContext.pages());
          const issueTicketButton = activePage
            .getByRole("button", { name: /出票并打印/ })
            .or(activePage.getByText("出票并打印", { exact: true }))
            .first();

          await expect(issueTicketButton).toBeVisible({ timeout: 30_000 });
          await issueTicketButton.click();
          await activePage.waitForTimeout(2_000);

          for (const openedPage of browserContext.pages()) {
            if (!pagesBeforePrinting.has(openedPage) && openedPage !== appPage) {
              await openedPage.close().catch(() => undefined);
            }
          }

          activePage = appPage;
        });
        """

        normalized = normalize_generated_code_for_runner(code)

        self.assertNotIn(".evaluate(", normalized)
        self.assertNotIn("addInitScript(", normalized)
        self.assertIn("clickTextAndMaybeSwitchPage(activePage, \"出票并打印\")", normalized)
        self.assertIn("expectActionCompleted", normalized)
        self.assertIn("expectActionCompleted,", normalized)
        self.assertIsNone(validate_generated_code_for_runner(normalized, check_runtime_env=False))

    def test_login_phone_and_sms_literals_render_as_runtime_env_references(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "username": "13800138000", "smsCode": "123456"}
              ]
            }
            """
        )
        task = TestTask(
            instruction="用手机号和短信验证码登录。",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, action_plan)

        self.assertIn("username: process.env.TEST_PHONE || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("13800138000", code)
        self.assertNotIn("123456", code)
        self.assertNotIn("password: process.env.TEST_PASSWORD", code)
        self.assertIsNone(
            validate_generated_code_for_runner(
                code,
                runtime_env={"TEST_PHONE": "13800138000", "TEST_SMS_CODE": "123456"},
            )
        )

    def test_runner_extracts_phone_sms_credentials_from_instruction(self) -> None:
        credentials = _runtime_credentials_from_instruction(
            "Use phone SMS login with phone 13800000000 and verification code 123456."
        )

        self.assertEqual("13800000000", credentials["TEST_PHONE"])
        self.assertEqual("123456", credentials["TEST_SMS_CODE"])

    def test_runner_does_not_parse_platform_contract_login_as_password(self) -> None:
        credentials = _runtime_credentials_from_instruction(
            """
            Platform runtime authentication contract:
            platform_auth_strategy=password_login
            If authentication is required, use account/password login with
            TEST_USERNAME and TEST_PASSWORD.
            End platform runtime authentication contract.

            Current route/case instruction:
            Open the government portal.
            """
        )

        self.assertNotIn("TEST_PASSWORD", credentials)

    def test_platform_scoped_password_overrides_instruction_guess_and_dsl(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "TEST_AUTH_STRATEGY": "password_login",
                "TEST_USERNAME": "platform-user",
                "TEST_PASSWORD": "platform-secret",
            },
            clear=True,
        ):
            credentials = _runtime_credentials_for_runner(
                "Use account/password login. password: wrong-instruction-value",
                {"TEST_PASSWORD": "wrong-dsl-value"},
            )

        self.assertEqual("platform-user", credentials["TEST_USERNAME"])
        self.assertEqual("platform-secret", credentials["TEST_PASSWORD"])

    def test_runner_extracts_phone_sms_credentials_from_action_dsl(self) -> None:
        credentials = runtime_credentials_from_action_dsl(
            '{"steps":[{"action":"login_with_fields","username":"13800000000","smsCode":"123456"}]}'
        )

        self.assertEqual("13800000000", credentials["TEST_PHONE"])
        self.assertEqual("123456", credentials["TEST_SMS_CODE"])

    def test_fill_field_credentials_render_as_env_and_are_injected_from_dsl(self) -> None:
        action_dsl = (
            '{"steps":['
            '{"action":"fill_field","label":"Phone","value":"13800000000"},'
            '{"action":"fill_field","label":"Verification code","value":"123456"}'
            ']}'
        )
        action_plan = parse_action_plan_json(action_dsl)

        code = render_playwright_test(
            TestTask(
                instruction="Use phone SMS login.",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            action_plan,
        )
        credentials = runtime_credentials_from_action_dsl(action_dsl)

        self.assertIn(".fill(process.env.TEST_PHONE || '')", code)
        self.assertIn(".fill(process.env.TEST_SMS_CODE || '')", code)
        self.assertNotIn("13800000000", code)
        self.assertNotIn("123456", code)
        self.assertEqual("13800000000", credentials["TEST_PHONE"])
        self.assertEqual("123456", credentials["TEST_SMS_CODE"])

    def test_login_fill_fields_merge_phone_and_sms_into_login_helper(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "fill_field", "label": "手机号", "value": "13800138000"},
                {"action": "fill_field", "label": "短信验证码", "value": "123456"},
                {"action": "click_text", "text": "登录"}
              ]
            }
            """
        )
        normalized = _align_action_plan_with_planner_contract(
            """
            ## Generator-Compatible Action Outline
            - login_with_fields with 手机号 `13800138000` and 短信验证码 `123456`.
            """,
            action_plan,
        )

        self.assertEqual(["login_with_fields"], [step.action for step in normalized.steps])
        login_step = normalized.steps[0]
        self.assertEqual("13800138000", getattr(login_step, "username"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))

    def test_phone_verification_code_is_sms_not_password_login(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "username": "13800000000", "captcha": "123456"}
              ]
            }
            """
        )
        approved_plan = """
        ## Generator-Compatible Action Outline
        - login_with_fields with \u624b\u673a\u53f7 `13800000000` and \u9a8c\u8bc1\u7801 `123456`.
        """

        normalized = _align_action_plan_with_planner_contract(approved_plan, action_plan)
        login_step = normalized.steps[0]
        self.assertEqual("123456", getattr(login_step, "sms_code"))
        self.assertIsNone(getattr(login_step, "captcha"))

        code = render_playwright_test(
            TestTask(
                instruction="\u4f7f\u7528\u624b\u673a\u53f7\u548c\u9a8c\u8bc1\u7801\u767b\u5f55",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            normalized,
        )

        self.assertIn("username: process.env.TEST_PHONE || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("13800000000", code)
        self.assertNotIn("123456", code)
        self.assertNotIn("password: process.env.TEST_PASSWORD", code)

    def test_phone_login_uses_plan_phone_when_model_omits_username(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "login_with_fields", "smsCode": "123456"}
              ]
            }
            """
        )
        approved_plan = """
        ## Generator-Compatible Action Outline
        - login_with_fields with \u624b\u673a\u53f7 `13800000000` and \u9a8c\u8bc1\u7801 `123456`.
        """

        normalized = _align_action_plan_with_planner_contract(approved_plan, action_plan)
        login_step = normalized.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))
        self.assertIsNone(getattr(login_step, "captcha"))

        code = render_playwright_test(
            TestTask(
                instruction="\u4f7f\u7528\u624b\u673a\u53f7\u548c\u9a8c\u8bc1\u7801\u767b\u5f55",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            normalized,
        )

        self.assertIn("username: process.env.TEST_PHONE || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("13800000000", code)
        self.assertNotIn("123456", code)
        self.assertNotIn("process.env.TEST_USERNAME", code)
        self.assertNotIn("password: process.env.TEST_PASSWORD", code)

    def test_phone_login_overrides_wrong_account_password_envs(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {
                  "action": "login_with_fields",
                  "usernameEnv": "ADMIN_USERNAME",
                  "passwordEnv": "ADMIN_PASSWORD",
                  "smsCode": "123456"
                }
              ]
            }
            """
        )
        approved_plan = """
        ## Generator-Compatible Action Outline
        - login_with_fields with \u624b\u673a\u53f7 `13800000000` and \u9a8c\u8bc1\u7801 `123456`.
        """

        normalized = _align_action_plan_with_planner_contract(approved_plan, action_plan)
        login_step = normalized.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("TEST_PHONE", getattr(login_step, "username_env"))
        self.assertEqual("TEST_PASSWORD", getattr(login_step, "password_env"))
        self.assertIsNone(getattr(login_step, "password"))

        code = render_playwright_test(
            TestTask(
                instruction="\u4f7f\u7528\u624b\u673a\u53f7\u548c\u9a8c\u8bc1\u7801\u767b\u5f55",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            normalized,
        )

        self.assertIn("username: process.env.TEST_PHONE || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("13800000000", code)
        self.assertNotIn("123456", code)
        self.assertNotIn("ADMIN_USERNAME", code)
        self.assertNotIn("ADMIN_PASSWORD", code)

    def test_platform_password_login_contract_overrides_phone_sms_guess(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {
                  "action": "login_with_fields",
                  "username": "13800000000",
                  "smsCode": "123456"
                }
              ]
            }
            """
        )
        approved_plan = """
        Platform runtime authentication contract:
        platform_auth_strategy=password_login
        Use account/password login with TEST_USERNAME and TEST_PASSWORD.
        A fixed captcha/verification-image value is configured as TEST_CAPTCHA; use it as captcha, not smsCode.

        ## Generator-Compatible Action Outline
        - login_with_fields on the login page. The page also contains a 手机号登录 tab, but this platform run uses password_login.
        """

        normalized = _align_action_plan_with_planner_contract(approved_plan, action_plan)
        login_step = normalized.steps[0]
        self.assertEqual("TEST_USERNAME", getattr(login_step, "username_env"))
        self.assertEqual("TEST_PASSWORD", getattr(login_step, "password_env"))
        self.assertIsNone(getattr(login_step, "username"))
        self.assertIsNone(getattr(login_step, "sms_code"))
        self.assertEqual("TEST_CAPTCHA", getattr(login_step, "captcha_env"))

        code = render_playwright_test(
            TestTask(
                instruction="Open the configured platform environment and log in.",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            normalized,
        )

        self.assertIn("username: process.env.TEST_USERNAME || ''", code)
        self.assertIn("password: process.env.TEST_PASSWORD || ''", code)
        self.assertIn("captcha: process.env.TEST_CAPTCHA || ''", code)
        self.assertNotIn("process.env.TEST_PHONE", code)
        self.assertNotIn("process.env.TEST_SMS_CODE", code)

    def test_conditional_runtime_credentials_do_not_force_login_for_public_page(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD"},{"action":"expect_text_visible","text":"Baidu"}]}'
        )
        approved_plan = """
        Platform runtime authentication contract:
        platform_auth_strategy=password_login
        platform_auth_required=conditional
        Do not add a login step merely because credentials are configured.
        End platform runtime authentication contract.

        ## Generator-Compatible Action Outline
        - expect_text_visible: Baidu
        - Remove the incorrectly inserted login_with_fields step.
        """

        normalized = _align_action_plan_with_planner_contract(approved_plan, action_plan)
        self.assertEqual(["expect_text_visible"], [step.action for step in normalized.steps])
        self.assertIn("removed login steps", "\n".join(normalized.notes))

    def test_required_platform_auth_collapses_field_fills_into_login_action(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action":"fill_field","label":"请输入账号或手机号","valueEnv":"TEST_USERNAME"},
                {"action":"fill_field","label":"请输入密码","valueEnv":"TEST_PASSWORD"},
                {"action":"fill_field","label":"验证码","valueEnv":"TEST_CAPTCHA"},
                {"action":"click_text","text":"登录"},
                {"action":"expect_page_interactive"}
              ]
            }
            """
        )
        contract = """
        Platform runtime authentication contract:
        platform_auth_strategy=password_login
        platform_auth_required=required
        TEST_CAPTCHA is available as captcha.
        End platform runtime authentication contract.

        ## Generator-Compatible Action Outline
        - login_with_fields using TEST_USERNAME, TEST_PASSWORD, and TEST_CAPTCHA.
        - expect_page_interactive after login.
        """

        normalized = _align_action_plan_with_planner_contract(contract, action_plan)

        self.assertEqual(
            ["login_with_fields", "expect_page_interactive"],
            [step.action for step in normalized.steps],
        )
        login = normalized.steps[0]
        self.assertEqual("TEST_USERNAME", login.username_env)
        self.assertEqual("TEST_PASSWORD", login.password_env)
        self.assertEqual("TEST_CAPTCHA", login.captcha_env)

    def test_manifest_visible_postcondition_is_restored_before_runner(self) -> None:
        task = TestTask(
            instruction=(
                "输入账号密码以及验证码登录测试平台。\n"
                "预期：登录后出现门户选择"
            ),
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"login_with_fields","captchaEnv":"TEST_CAPTCHA"},'
            '{"action":"click_text","text":"政务门户"},'
            '{"action":"expect_page_interactive"}]}'
        )

        normalized = _enforce_instruction_scope(task, action_plan)

        self.assertEqual(
            ["login_with_fields", "expect_text_visible", "click_text", "expect_page_interactive"],
            [step.action for step in normalized.steps],
        )
        self.assertEqual("门户选择", normalized.steps[1].text)
        self.assertIn("immutable requirement Manifest", "\n".join(normalized.notes))

    def test_setup_assertions_are_not_duplicated_at_child_tail(self) -> None:
        task = TestTask(
            instruction=(
                "## 前置条件\n"
                "预期：登录后出现门户选择。页面应显示门户选择、请选择门户、选择门户、政务门户。\n"
                "## 步骤与预期\n"
                "进入政务门户后页面应显示应用入口。\n"
                "搜索并选择移风易俗长乐，预期搜索结果包含移风易俗长乐。\n"
                "点击办酒场所，预期页面显示办酒场所。"
            ),
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        setup_dsl = """
        {
          "steps": [
            {"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD"},
            {"action":"expect_any_text_visible","texts":["门户选择","请选择门户","选择门户","政务门户"]},
            {"action":"click_menu_item","text":"政务门户"},
            {"action":"expect_text_visible","text":"政务门户"}
          ]
        }
        """
        case_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action":"search_and_select","label":"应用入口搜索框 / 输入关键字进行搜索","value":"移风易俗长乐","resultText":"移风易俗长乐"},
                {"action":"click_menu_item","text":"办酒场所"},
                {"action":"take_evidence_screenshot","name":"child-final.png"}
              ]
            }
            """
        )

        scoped = _enforce_instruction_scope(
            task,
            case_plan,
            setup_action_dsl=setup_dsl,
        )
        composed = compose_action_plan_with_setup(setup_dsl, scoped)

        self.assertEqual(1, sum(getattr(step, "text", "") == "政务门户" for step in composed.steps if step.action == "expect_text_visible"))
        self.assertEqual(1, sum(step.action == "expect_any_text_visible" for step in composed.steps))
        child_actions = [step.action for step in scoped.steps]
        search_index = child_actions.index("search_and_select")
        self.assertEqual("expect_text_visible", child_actions[search_index - 1])
        self.assertEqual("应用入口", scoped.steps[search_index - 1].text)
        self.assertEqual("expect_text_visible", child_actions[search_index + 1])
        self.assertEqual("移风易俗长乐", scoped.steps[search_index + 1].text)
        venue_click = child_actions.index("click_menu_item")
        self.assertEqual("办酒场所", scoped.steps[venue_click + 1].text)
        self.assertTrue(all(getattr(step, "text", "") != "门户选择" for step in scoped.steps))

    def test_phone_login_uses_original_goal_phone_when_approved_plan_omits_literal(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {
                  "action": "login_with_fields",
                  "usernameEnv": "TEST_PHONE",
                  "passwordEnv": "TEST_PASSWORD",
                  "smsCode": "123456"
                }
              ]
            }
            """
        )
        contract_text = """
        \u767b\u5f55\u4fe1\u606f\uff08\u624b\u673a\u53f7\u767b\u5f55\uff09\uff1a\u624b\u673a\u53f7\uff1a13800000000\uff0c\u9a8c\u8bc1\u7801\uff1a123456

        ## Generator-Compatible Action Outline
        - login_with_fields with \u7528\u6237\u63d0\u4f9b\u7684\u624b\u673a\u53f7 and \u9a8c\u8bc1\u7801 `123456`.
        """

        normalized = _align_action_plan_with_planner_contract(contract_text, action_plan)
        login_step = normalized.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("TEST_PHONE", getattr(login_step, "username_env"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))
        self.assertIsNone(getattr(login_step, "password"))

        code = render_playwright_test(
            TestTask(
                instruction="\u4f7f\u7528\u624b\u673a\u53f7\u548c\u9a8c\u8bc1\u7801\u767b\u5f55",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            ),
            normalized,
        )

        self.assertIn("username: process.env.TEST_PHONE || ''", code)
        self.assertIn("smsCode: process.env.TEST_SMS_CODE || ''", code)
        self.assertNotIn("13800000000", code)
        self.assertNotIn("123456", code)
        self.assertNotIn("TEST_USERNAME", code)
        self.assertNotIn("TEST_PASSWORD", code)

    def test_phone_login_contract_inserts_literal_login_when_setup_is_absent(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "click_text", "text": "\\u653f\\u52a1\\u95e8\\u6237"}
              ]
            }
            """
        )

        normalized = _align_action_plan_with_planner_contract(
            "\u767b\u5f55\u4fe1\u606f\uff08\u624b\u673a\u53f7\u767b\u5f55\uff09\uff1a\u624b\u673a\u53f7\uff1a13800000000\uff0c\u9a8c\u8bc1\u7801\uff1a123456",
            action_plan,
        )

        self.assertEqual("login_with_fields", normalized.steps[0].action)
        login_step = normalized.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))

    def test_generic_verification_fill_in_phone_login_becomes_sms_code(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "fill_field", "label": "\u8bf7\u8f93\u5165\u624b\u673a\u53f7", "value": "13800000000"},
                {"action": "fill_field", "label": "\u8bf7\u8f93\u5165\u9a8c\u8bc1\u7801", "value": "123456"},
                {"action": "click_text", "text": "\u767b\u5f55"}
              ]
            }
            """
        )

        normalized = _align_action_plan_with_planner_contract(
            """
            ## Generator-Compatible Action Outline
            - login_with_fields with \u624b\u673a\u53f7 `13800000000` and \u9a8c\u8bc1\u7801 `123456`.
            """,
            action_plan,
        )

        self.assertEqual(["login_with_fields"], [step.action for step in normalized.steps])
        login_step = normalized.steps[0]
        self.assertEqual("13800000000", getattr(login_step, "username"))
        self.assertEqual("123456", getattr(login_step, "sms_code"))
        self.assertIsNone(getattr(login_step, "captcha"))

    def test_setup_action_dsl_prevents_duplicate_login_contract_insertion(self) -> None:
        action_plan = parse_action_plan_json(
            """
            {
              "steps": [
                {"action": "expect_text_visible", "text": "政务门户"},
                {"action": "take_evidence_screenshot", "name": "portal.png"}
              ]
            }
            """
        )

        normalized = _align_action_plan_with_planner_contract(
            """
            ## Generator-Compatible Action Outline
            - login_with_fields with 手机号 and 验证码.
            - expect_text_visible 政务门户.
            """,
            action_plan,
            setup_action_dsl='{"steps":[{"action":"click_text","text":"手机号登录"}]}',
        )

        self.assertNotIn("login_with_fields", [step.action for step in normalized.steps])
        self.assertIn("skipped login_with_fields insertion", "\n".join(normalized.notes))


if __name__ == "__main__":
    unittest.main()
