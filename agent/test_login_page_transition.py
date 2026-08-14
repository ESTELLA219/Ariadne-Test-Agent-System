from pathlib import Path
import unittest

from agent.action_codegen import render_playwright_test
from agent.action_schema import parse_action_plan_json
from agent.schemas import TestTask


class LoginPageTransitionTests(unittest.TestCase):
    def test_login_helper_tracks_post_login_pages_instead_of_waiting_on_closed_page(self) -> None:
        source = Path(__file__).resolve().parents[1].joinpath("tests", "helpers", "login.ts").read_text(
            encoding="utf-8"
        )

        self.assertIn("Promise<Page>", source)
        self.assertIn("context.pages().filter((candidate) => !candidate.isClosed()).reverse()", source)
        self.assertIn("const candidate = candidates[0]", source)
        self.assertIn("if (candidate.url() !== startUrl)", source)
        self.assertIn("return candidate", source)
        self.assertNotIn("return candidates[0]", source)
        self.assertNotIn("await page.waitForTimeout(500);", source)

    def test_codegen_replaces_active_page_with_login_helper_result(self) -> None:
        plan = parse_action_plan_json(
            '{"steps":[{"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD"}]}'
        )
        task = TestTask(
            instruction="Log in and open the portal.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        code = render_playwright_test(task, plan)

        self.assertIn("activePage = await loginWithFields(activePage, {", code)
        self.assertIn("username: process.env.TEST_USERNAME || ''", code)
        self.assertIn("password: process.env.TEST_PASSWORD || ''", code)


if __name__ == "__main__":
    unittest.main()
