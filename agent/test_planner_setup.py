from __future__ import annotations

import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.browser_preflight import BrowserPreflightResult
from agent.action_schema import parse_action_plan_json
from agent.planner import plan_from_site
from agent.planner_setup import (
    _checkpoint_already_satisfied,
    _first_ref,
    _snapshot_looks_like_login_form,
    _snapshot_preview,
    execute_planner_setup_action_dsl,
)
from agent.schemas import TestTask


DEFAULT_SNAPSHOT = "\n".join(
    [
        "- textbox Phone [ref=phone]",
        "- textbox Password [ref=password]",
        "- textbox Captcha [ref=captcha]",
        "- button Login [ref=login]",
        "- button Portal [ref=portal]",
        "- text Workspace",
    ]
)


class FakeTool:
    def __init__(
        self,
        name: str,
        calls: list[tuple[str, dict]],
        snapshot_text: str | list[str],
        *,
        strict_missing: bool = False,
        current_url: str = "",
        current_schema: bool = False,
    ) -> None:
        self.name = name
        self.calls = calls
        self.snapshot_text = snapshot_text
        self.strict_missing = strict_missing
        self.current_url = current_url
        self.args_schema = (
            {"properties": {"element": {"type": "string"}, "target": {"type": "string"}}}
            if current_schema and name in {"browser_click", "browser_type", "browser_select_option"}
            else None
        )

    async def ainvoke(self, args: dict) -> object:
        if self.strict_missing and self.name in {"browser_click", "browser_type", "browser_select_option"} and not args.get("ref"):
            raise TimeoutError(f"missing element {args.get('element')}")
        self.calls.append((self.name, args))
        if self.name == "browser_snapshot":
            if isinstance(self.snapshot_text, list):
                if len(self.snapshot_text) > 1:
                    return self.snapshot_text.pop(0)
                return self.snapshot_text[0] if self.snapshot_text else ""
            return self.snapshot_text
        if self.name == "browser_tabs":
            return [{"url": self.current_url, "selected": True}]
        return {"ok": True}


class FakeMcp:
    def __init__(
        self,
        snapshot_text: str | list[str] = DEFAULT_SNAPSHOT,
        *,
        strict_missing: bool = False,
        current_url: str = "",
        include_select: bool = False,
        current_schema: bool = False,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.tools = [
            FakeTool("browser_snapshot", self.calls, snapshot_text, strict_missing=strict_missing, current_url=current_url),
            FakeTool("browser_type", self.calls, snapshot_text, strict_missing=strict_missing, current_url=current_url, current_schema=current_schema),
            FakeTool("browser_click", self.calls, snapshot_text, strict_missing=strict_missing, current_url=current_url, current_schema=current_schema),
            FakeTool("browser_wait_for", self.calls, snapshot_text, strict_missing=strict_missing, current_url=current_url),
            FakeTool("browser_tabs", self.calls, snapshot_text, strict_missing=strict_missing, current_url=current_url),
        ]
        if include_select:
            self.tools.append(
                FakeTool(
                    "browser_select_option",
                    self.calls,
                    snapshot_text,
                    strict_missing=strict_missing,
                    current_url=current_url,
                )
            )
        self.connected = True
        self.tool_names = [tool.name for tool in self.tools]


class PlannerSetupTests(unittest.IsolatedAsyncioTestCase):
    def test_page_panel_checkpoint_recognizes_reached_target_without_weakening_all_of(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"expect_page_or_panel_contains","texts":["政务门户","应用入口"]}]}'
        )

        self.assertFalse(
            _checkpoint_already_satisfied('- button "政务门户" [ref=e401]', action_plan)
        )
        self.assertTrue(
            _checkpoint_already_satisfied(
                '- button "政务门户" [ref=e401]\n- heading "应用入口" [ref=e403]',
                action_plan,
            )
        )

    def test_transient_page_panel_checkpoint_never_marks_setup_complete(self) -> None:
        action_plan = parse_action_plan_json(
            '{"steps":[{"action":"expect_page_or_panel_contains","texts":["加载中"]}]}'
        )

        self.assertFalse(_checkpoint_already_satisfied('- status "加载中"', action_plan))

    def test_login_transition_default_allows_slow_portal_loading(self) -> None:
        from agent.planner_setup import _login_success_timeout_seconds

        with patch.dict("os.environ", {"PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": ""}, clear=False):
            self.assertGreaterEqual(_login_success_timeout_seconds(), 30)

    def test_portal_chooser_is_treated_as_authenticated_intermediate_state(self) -> None:
        snapshot = "\n".join(
            [
                '- textbox "账号" [ref=e44]',
                '- textbox "密码" [ref=e52]',
                '- button "登录" [ref=e67]',
                '- generic [ref=e84]:',
                '  - generic [ref=e85]: 请选择门户',
                '  - generic [ref=e94]: 政务门户',
            ]
        )

        self.assertFalse(_snapshot_looks_like_login_form(snapshot))

    def test_snapshot_preview_preserves_mcp_text_block_lines(self) -> None:
        preview = _snapshot_preview(
            [{"type": "text", "text": '- generic [ref=e22]\n- textbox "账号" [ref=e44]'}]
        )

        self.assertEqual('- generic [ref=e22]\n- textbox "账号" [ref=e44]', preview)

    def test_login_field_ref_ignores_matching_login_mode_tab(self) -> None:
        snapshot = "\n".join(
            [
                '- tab "手机号登录" [ref=e40]',
                '- textbox "用户名登录 手机号登录" [ref=e44]',
                '  - /placeholder: 请输入账号或手机号',
            ]
        )

        _, ref = _first_ref(
            snapshot,
            ("手机号", "账号", "用户名"),
            role_markers=("textbox", "combobox", "input"),
        )

        self.assertEqual("e44", ref)

    def test_login_button_ref_prefers_exact_button_over_login_mode_tab(self) -> None:
        snapshot = "\n".join(
            [
                '- tab "用户名登录" [selected] [ref=e38]',
                '- tab "手机号登录" [ref=e39]',
                '- button "登录" [ref=e66]',
            ]
        )

        _, ref = _first_ref(
            snapshot,
            ("登录", "登陆", "Login"),
            role_markers=("button", "link", "tab", "menuitem"),
        )

        self.assertEqual("e66", ref)

    async def test_replays_navigation_setup_steps(self) -> None:
        mcp = FakeMcp()
        setup = """
        {
          "steps": [
            {"action": "fill_field", "label": "Phone", "value": "13800000000"},
            {"action": "click_text", "text": "Portal"},
            {"action": "expect_text_visible", "text": "Workspace"}
          ]
        }
        """

        result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        type_calls = [args for name, args in mcp.calls if name == "browser_type"]
        click_calls = [args for name, args in mcp.calls if name == "browser_click"]
        self.assertEqual([{"element": "Phone", "text": "13800000000", "ref": "phone"}], type_calls)
        self.assertEqual([{"element": "Portal", "ref": "portal"}], click_calls)
        self.assertIn("Planner setup replayed verified setup Action DSL", "\n".join(result.steps))

    async def test_replays_navigation_with_current_playwright_mcp_target_schema(self) -> None:
        mcp = FakeMcp(current_schema=True)
        setup = """
        {
          "steps": [
            {"action": "fill_field", "label": "Phone", "value": "13800000000"},
            {"action": "click_text", "text": "Portal"}
          ]
        }
        """

        result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        type_calls = [args for name, args in mcp.calls if name == "browser_type"]
        click_calls = [args for name, args in mcp.calls if name == "browser_click"]
        self.assertEqual([{"element": "Phone", "text": "13800000000", "target": "phone"}], type_calls)
        self.assertEqual([{"element": "Portal", "target": "portal"}], click_calls)

    async def test_replays_select_option_setup_step_with_ref(self) -> None:
        snapshot = "\n".join(
            [
                "- combobox Scenic spot [ref=scenic]",
                "- option Flower World [ref=flower]",
                "- text Ticketing",
            ]
        )
        mcp = FakeMcp(snapshot_text=snapshot, strict_missing=True, include_select=True)
        setup = """
        {
          "steps": [
            {"action": "select_option", "label": "Scenic spot", "option": "Flower World"}
          ]
        }
        """

        result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        select_calls = [args for name, args in mcp.calls if name == "browser_select_option"]
        self.assertEqual([{"element": "Scenic spot", "values": ["Flower World"], "ref": "scenic"}], select_calls)
        self.assertIn("Planner setup selected 'Flower World' from 'Scenic spot'.", "\n".join(result.steps))

    async def test_transient_sms_assertion_is_soft_during_setup_replay(self) -> None:
        snapshot = "\n".join(
            [
                "- textbox 请输入手机号 [ref=phone]",
                "- textbox 请输入验证码 [ref=code]",
                "- button 发送验证码 [ref=send]",
                "- button 登录 [ref=login]",
            ]
        )
        mcp = FakeMcp(snapshot_text=snapshot, current_url="https://example.test/app/#/workspace")
        setup = """
        {
          "steps": [
            {"action": "fill_field", "label": "请输入手机号", "value": "13800000000"},
            {"action": "click_text", "text": "发送验证码"},
            {"action": "expect_any_text_visible", "texts": ["重新发送", "重新发送(", "发送验证码"]},
            {"action": "fill_field", "label": "请输入验证码", "value": "123456"},
            {"action": "click_text", "text": "登录"},
            {"action": "expect_text_visible", "text": "Workspace"}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "PLANNER_SETUP_LOGIN_SETTLE_SECONDS": "0",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertFalse(result.setup_blocked)
        wait_texts = [args.get("text") for name, args in mcp.calls if name == "browser_wait_for" and args.get("text")]
        self.assertEqual(["Workspace"], wait_texts)
        typed_values = [args.get("text") for name, args in mcp.calls if name == "browser_type"]
        self.assertIn("123456", typed_values)
        self.assertIn("transient checkpoint", "\n".join(result.steps))

    async def test_sms_login_form_residue_blocks_after_submitted_setup(self) -> None:
        snapshot = "\n".join(
            [
                "- textbox 请输入手机号 [ref=phone]",
                "- textbox 请输入验证码 [ref=code]",
                "- button 发送验证码 [ref=send]",
                "- button 登录 [ref=login]",
                "- text Workbench",
            ]
        )
        mcp = FakeMcp(snapshot_text=snapshot, current_url="https://example.test/app/#/login")
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "username": "13800000000", "smsCode": "123456"},
            {"action": "expect_any_text_visible", "texts": ["Workbench", "Portal"]}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "PLANNER_SETUP_LOGIN_SETTLE_SECONDS": "0",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertTrue(result.login_submitted)
        self.assertTrue(result.setup_blocked)
        self.assertTrue(result.post_setup_still_login)
        self.assertIn("仍停留在登录界面", result.warning)

    async def test_skips_replay_when_route_checkpoint_is_already_visible(self) -> None:
        mcp = FakeMcp(snapshot_text="- text Workbench [ref=workspace]\n- text Terminal")
        setup = """
        {
          "steps": [
            {"action": "click_text", "text": "Portal"},
            {"action": "expect_text_visible", "text": "Workbench"}
          ]
        }
        """

        result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertFalse(result.executed)
        self.assertFalse(result.setup_blocked)
        self.assertEqual([], [args for name, args in mcp.calls if name in {"browser_click", "browser_type"}])
        self.assertIn("checkpoint is already visible", "\n".join(result.steps))

    async def test_replays_login_with_fields_setup_step(self) -> None:
        mcp = FakeMcp()
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "13800000000",
                "TEST_PASSWORD": "secret-pass",
                "TEST_CAPTCHA": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        type_calls = [args for name, args in mcp.calls if name == "browser_type"]
        click_calls = [args for name, args in mcp.calls if name == "browser_click"]
        self.assertEqual(
            [
                {"element": "phone", "text": "13800000000", "ref": "phone"},
                {"element": "password", "text": "secret-pass", "ref": "password"},
                {"element": "captcha", "text": "1", "ref": "captcha"},
            ],
            type_calls,
        )
        self.assertEqual([{"element": "Login", "ref": "login"}], click_calls)
        self.assertIn("Planner setup replayed login_with_fields", "\n".join(result.steps))
        self.assertNotIn("skipped login_with_fields", "\n".join(result.steps))

    async def test_login_setup_waits_for_spa_form_controls_before_filling(self) -> None:
        splash = '- img "Logo" [ref=logo]'
        mcp = FakeMcp(snapshot_text=[splash, splash, DEFAULT_SNAPSHOT])
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "platform-user",
                "TEST_PASSWORD": "platform-secret",
                "TEST_CAPTCHA": "1",
                "PLANNER_SETUP_LOGIN_FORM_TIMEOUT_SECONDS": "3",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.login_submitted)
        type_calls = [args for name, args in mcp.calls if name == "browser_type"]
        self.assertEqual(3, len(type_calls))
        self.assertEqual("platform-user", type_calls[0]["text"])
        self.assertEqual("platform-secret", type_calls[1]["text"])
        self.assertEqual("1", type_calls[2]["text"])
        self.assertIn("observed the required semantic login controls", "\n".join(result.steps))

    async def test_login_setup_accepts_an_existing_authenticated_workbench(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    '- menubar [ref=nav]',
                    '- menuitem "工作台" [ref=workbench]',
                    '- textbox "输入关键字进行搜索" [ref=search]',
                    '- text 应用入口',
                ]
            ),
            current_url="https://example.test/#/workbench/index",
            strict_missing=True,
        )
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD"},
            {"action": "expect_text_visible", "text": "Target business page"}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "platform-user",
                "TEST_PASSWORD": "platform-secret",
                "PLANNER_SETUP_LOGIN_FORM_TIMEOUT_SECONDS": "2",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertFalse(result.setup_blocked)
        self.assertFalse(result.login_submitted)
        self.assertFalse(result.post_setup_still_login)
        self.assertEqual([], [args for name, args in mcp.calls if name in {"browser_type", "browser_click"}])
        self.assertIn("already satisfied", "\n".join(result.steps))

    async def test_login_setup_uses_url_checkpoint_success_signal(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    "- textbox Phone [ref=phone]",
                    "- textbox Password [ref=password]",
                    "- textbox Captcha [ref=captcha]",
                    "- button Login [ref=login]",
                    "- text Workbench",
                ]
            ),
            current_url="https://example.test/tenant/#/workbench/index",
        )
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"},
            {"action": "expect_url_contains", "text": "/workbench"},
            {"action": "expect_any_text_visible", "texts": ["Workbench", "Portal"]}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "13800000000",
                "TEST_PASSWORD": "secret-pass",
                "TEST_CAPTCHA": "1",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertFalse(result.setup_blocked)
        self.assertFalse(result.post_setup_still_login)
        self.assertIn("expected URL checkpoint", "\n".join(result.steps))

    async def test_login_form_residue_blocks_even_when_checkpoint_text_is_visible(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    "- textbox Phone [ref=phone]",
                    "- textbox Password [ref=password]",
                    "- textbox Captcha [ref=captcha]",
                    "- button Login [ref=login]",
                    "- text Workbench",
                    "- text Portal",
                ]
            )
        )
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"},
            {"action": "expect_any_text_visible", "texts": ["Workbench", "Portal"]}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "13800000000",
                "TEST_PASSWORD": "secret-pass",
                "TEST_CAPTCHA": "1",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertTrue(result.setup_blocked)
        self.assertTrue(result.post_setup_still_login)
        self.assertIn("仍停留在登录界面", result.warning)
        self.assertIn("ignored text checkpoint", "\n".join(result.steps))

    async def test_url_checkpoint_allows_login_form_residue_text_after_success(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    "- textbox Phone [ref=phone]",
                    "- textbox Password [ref=password]",
                    "- textbox Captcha [ref=captcha]",
                    "- button Login [ref=login]",
                    "- text Workbench",
                    "- text Portal",
                ]
            ),
            current_url="https://example.test/tenant/#/workbench/index",
        )
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"},
            {"action": "expect_url_contains", "text": "/workbench"},
            {"action": "expect_any_text_visible", "texts": ["Workbench", "Portal"]}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "13800000000",
                "TEST_PASSWORD": "secret-pass",
                "TEST_CAPTCHA": "1",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertFalse(result.setup_blocked)
        self.assertFalse(result.post_setup_still_login)
        self.assertIn("expected URL checkpoint", "\n".join(result.steps))

    async def test_missing_url_checkpoint_is_not_overridden_by_login_page_text(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    "- textbox Phone [ref=phone]",
                    "- textbox Password [ref=password]",
                    "- textbox Captcha [ref=captcha]",
                    "- button Login [ref=login]",
                    "- button Portal [ref=portal]",
                    "- text Workbench",
                    "- text Portal",
                ]
            ),
            current_url="https://example.test/tenant/#/login",
        )
        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"},
            {"action": "click_text", "text": "Portal"},
            {"action": "expect_url_contains", "text": "/workbench"},
            {"action": "expect_any_text_visible", "texts": ["Workbench", "Portal"]}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {
                "TEST_USERNAME": "13800000000",
                "TEST_PASSWORD": "secret-pass",
                "TEST_CAPTCHA": "1",
                "PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1",
            },
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertTrue(result.setup_blocked)
        self.assertTrue(result.post_setup_still_login)
        self.assertIn("could not verify URL contains '/workbench'", result.warning)
        self.assertIn("ignored text checkpoint after missing URL", "\n".join(result.steps))

    async def test_missing_terminal_url_after_login_continues_from_authenticated_state(self) -> None:
        mcp = FakeMcp(
            snapshot_text="\n".join(
                [
                    "- button Login [ref=login]",
                    "- text Workbench",
                    "- text Product entry",
                ]
            ),
            current_url="https://example.test/tenant/#/workbench/index",
        )
        setup = """
        {
          "steps": [
            {"action": "click_text", "text": "Login"},
            {"action": "expect_url_contains", "text": "/ticketing"}
          ]
        }
        """

        with patch.dict(
            "os.environ",
            {"PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS": "1"},
            clear=False,
        ):
            result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertTrue(result.executed)
        self.assertTrue(result.login_submitted)
        self.assertFalse(result.setup_blocked)
        self.assertFalse(result.post_setup_still_login)
        self.assertIn("could not verify URL contains '/ticketing'", result.warning)
        self.assertIn("missing URL checkpoint as soft after login succeeded", "\n".join(result.steps))

    async def test_leaves_terminal_table_actions_for_planner_and_generator(self) -> None:
        mcp = FakeMcp()
        setup = """
        {
          "steps": [
            {"action": "click_table_row_action", "rowText": "ORDER-001", "actionText": "View"}
          ]
        }
        """

        result = await execute_planner_setup_action_dsl(mcp, setup)

        self.assertFalse(result.executed)
        self.assertEqual([], mcp.calls)
        self.assertIn("not a reusable setup navigation action", "\n".join(result.steps))

    async def test_planner_replays_setup_before_llm_exploration(self) -> None:
        mcp = FakeMcp()
        captured: dict[str, object] = {}

        class FakeGraph:
            async def ainvoke(self, state: dict, config: dict) -> dict:
                captured["prompt"] = state["messages"][-1].content
                return {
                    "messages": [*state["messages"], AIMessage(content="# Test Goal\n\nExplore after setup.")],
                    "steps": ["Planner explored from the replayed setup checkpoint."],
                }

        def fake_build_graph(*args: object, **kwargs: object) -> FakeGraph:
            captured["max_tool_calls"] = kwargs.get("max_tool_calls")
            return FakeGraph()

        async def fake_preflight(**kwargs: object) -> BrowserPreflightResult:
            return BrowserPreflightResult(steps=["Planner preflight ran."], snapshot_text="login page")

        setup = """
        {
          "steps": [
            {"action": "fill_field", "label": "Phone", "value": "13800000000"},
            {"action": "click_text", "text": "Portal"}
          ]
        }
        """

        with (
            patch("agent.planner.run_browser_preflight", side_effect=fake_preflight),
            patch("agent.graph._build_graph", side_effect=fake_build_graph),
        ):
            result = await plan_from_site(
                task=TestTask(
                    instruction="Open the terminal page from the portal.",
                    initial_url="https://example.test",
                    llm_provider="fake",
                    llm_model="fake-model",
                ),
                mcp=mcp,
                provider_id="fake",
                model_name="fake-model",
                explorer_enabled=True,
                prepared_case_context="Verified setup reaches the portal.",
                setup_action_dsl=setup,
            )

        self.assertTrue(result.success)
        self.assertGreater(int(captured["max_tool_calls"]), 0)
        self.assertIn("post-setup snapshot", str(captured["prompt"]))
        self.assertIn("Planner setup replayed verified setup Action DSL", "\n".join(result.steps))
        self.assertTrue(any(name == "browser_type" for name, _args in mcp.calls))
        self.assertTrue(any(name == "browser_click" for name, _args in mcp.calls))

    async def test_planner_stops_fast_when_replayed_login_stays_on_login_page(self) -> None:
        mcp = FakeMcp()

        async def fake_preflight(**kwargs: object) -> BrowserPreflightResult:
            return BrowserPreflightResult(steps=["Planner preflight ran."], snapshot_text="login page")

        setup = """
        {
          "steps": [
            {"action": "login_with_fields", "usernameEnv": "TEST_USERNAME", "passwordEnv": "TEST_PASSWORD", "captchaEnv": "TEST_CAPTCHA"}
          ]
        }
        """

        with (
            patch.dict(
                "os.environ",
                {
                    "TEST_USERNAME": "13800000000",
                    "TEST_PASSWORD": "secret-pass",
                    "TEST_CAPTCHA": "1",
                    "PLANNER_SETUP_LOGIN_SETTLE_SECONDS": "0",
                },
                clear=False,
            ),
            patch("agent.planner.run_browser_preflight", side_effect=fake_preflight),
            patch("agent.graph._build_graph", side_effect=AssertionError("Explorer should not run")),
        ):
            result = await plan_from_site(
                task=TestTask(
                    instruction="Open the terminal page from the portal.",
                    initial_url="https://example.test",
                    llm_provider="fake",
                    llm_model="fake-model",
                ),
                mcp=mcp,
                provider_id="fake",
                model_name="fake-model",
                explorer_enabled=True,
                prepared_case_context="Verified setup reaches the portal.",
                setup_action_dsl=setup,
            )

        self.assertFalse(result.success)
        self.assertIn("仍停留在登录界面", result.error or "")
        self.assertIn("TEST_USERNAME/TEST_PASSWORD/TEST_CAPTCHA", result.error or "")
        self.assertIn("prevents a long tool loop", "\n".join(result.steps))

    async def test_planner_stops_fast_when_generic_login_setup_cannot_start(self) -> None:
        mcp = FakeMcp(snapshot_text="- text 产品关联同个应用-boss [ref=product]", strict_missing=True)

        async def fake_preflight(**kwargs: object) -> BrowserPreflightResult:
            return BrowserPreflightResult(steps=["Planner preflight ran."], snapshot_text="post-login stale page")

        setup = """
        {
          "steps": [
            {"action": "click_text", "text": "手机号登录"},
            {"action": "fill_field", "label": "请输入手机号", "value": "13800000000"},
            {"action": "click_text", "text": "登录"},
            {"action": "expect_text_visible", "text": "政务门户"}
          ]
        }
        """

        with (
            patch("agent.planner.run_browser_preflight", side_effect=fake_preflight),
            patch("agent.graph._build_graph", side_effect=AssertionError("Explorer should not run")),
        ):
            result = await plan_from_site(
                task=TestTask(
                    instruction="从政务门户进入购票页。",
                    initial_url="https://example.test",
                    llm_provider="fake",
                    llm_model="fake-model",
                ),
                mcp=mcp,
                provider_id="fake",
                model_name="fake-model",
                explorer_enabled=True,
                prepared_case_context="Verified setup reaches the portal.",
                setup_action_dsl=setup,
            )

        self.assertFalse(result.success)
        self.assertIn("没有找到可点击", result.error or "")
        self.assertIn("phone/SMS login values", result.error or "")
        self.assertNotIn("TEST_USERNAME/TEST_PASSWORD", result.error or "")
        self.assertIn("prevents a long tool loop", "\n".join(result.steps))


if __name__ == "__main__":
    unittest.main()
