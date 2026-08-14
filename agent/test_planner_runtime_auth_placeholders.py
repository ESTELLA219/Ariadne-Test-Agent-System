import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.browser_preflight import BrowserPreflightResult
from agent.planner import _build_planner_raw_message, plan_from_site
from agent.schemas import TestTask


class PlannerRuntimeAuthPlaceholderTests(unittest.TestCase):
    def test_runtime_secret_identifiers_are_never_presented_as_literal_values(self) -> None:
        task = TestTask(
            instruction="Log in and open the government portal.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        with patch.dict(
            "os.environ",
            {"TEST_USERNAME": "admin", "TEST_PASSWORD": "secret", "TEST_CAPTCHA": "1234"},
            clear=False,
        ):
            message = _build_planner_raw_message(task)

        self.assertIn("environment-variable identifiers, not literal credentials", message)
        self.assertIn("Do not type those names with browser tools", message)
        self.assertIn("Never type the text TEST_CAPTCHA into the page", message)
class PlannerRuntimeAuthRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_page_does_not_trigger_planner_prelogin_or_hard_block(self) -> None:
        login_snapshot = '\n'.join(
            [
                '- textbox "Account" [ref=username]',
                '- textbox "Password" [ref=password]',
                '- button "Login" [ref=login]',
            ]
        )

        class FakeMcp:
            tools: list[object] = []
            connected = True
            tool_names: list[str] = []

        class FakeGraph:
            async def ainvoke(self, state: dict, config: dict) -> dict:
                return {
                    "messages": [*state["messages"], AIMessage(content="# Test Goal\n\nUse env-backed login in Generator/Runner.")],
                    "steps": ["Planner returned a plan without deterministic pre-login."],
                }

        async def fake_preflight(**kwargs: object) -> BrowserPreflightResult:
            return BrowserPreflightResult(steps=["Planner preflight ran."], snapshot_text=login_snapshot)

        task = TestTask(
            instruction="Log in and open order management.",
            initial_url="https://example.test",
            llm_provider="fake",
            llm_model="fake-model",
        )
        with (
            patch.dict(
                "os.environ",
                {"TEST_AUTH_STRATEGY": "password_login", "TEST_USERNAME": "user", "TEST_PASSWORD": "secret"},
                clear=False,
            ),
            patch("agent.planner.run_browser_preflight", side_effect=fake_preflight),
            patch("agent.graph._build_graph", return_value=FakeGraph()),
        ):
            result = await plan_from_site(
                task=task,
                mcp=FakeMcp(),
                provider_id="fake",
                model_name="fake-model",
                explorer_enabled=True,
            )

        self.assertTrue(result.success)
        self.assertNotIn("PLANNER_RUNTIME_LOGIN_BLOCKED", result.error or "")
        self.assertIn("without deterministic pre-login", "\n".join(result.steps))
