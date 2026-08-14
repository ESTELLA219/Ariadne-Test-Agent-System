from __future__ import annotations

import hashlib
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from agent.generator import _build_generator_message
from agent.context_budget import estimate_text_tokens
from agent.platform_generation_context import (
    build_platform_prerequisite_bundle,
    extract_parent_setup_action_dsl,
    render_platform_generation_context,
)
from agent.action_schema import parse_action_plan_json
from agent.schemas import TestTask
from agent.service_schemas import (
    PlatformBatchCase,
    PlatformDirectParentCaseVersion,
    PlatformGenerationContext,
    PlatformGenerationStep,
)


def _context(*, source: str = "// INTERNAL_PARENT_SOURCE\n") -> PlatformGenerationContext:
    return PlatformGenerationContext(
        target_platform_case_id="case-c",
        target_case_in_graph=True,
        project_case_graph_updated_at="2026-08-03T08:00:00.000Z",
        direct_parent_case_versions=[
            PlatformDirectParentCaseVersion(
                platform_case_id="case-b",
                platform_case_version_id="case-b-v3",
                version_number=3,
                case_code="B",
                name="登录政务门户",
                description="登录后进入政务门户。",
                precondition="账号可用。",
                steps=[
                    PlatformGenerationStep(
                        id="step-b-1",
                        action="登录并进入政务门户",
                        expected_result="政务门户首页出现",
                    )
                ],
                source_content=source,
                source_content_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
                created_at="2026-08-03T07:00:00.000Z",
            )
        ],
    )


class PlatformGenerationContextTests(unittest.TestCase):
    def test_mcp_snake_case_payload_matches_agent_schema(self) -> None:
        source = "// exact source bytes\r\n"
        item = PlatformBatchCase.model_validate(
            {
                "platform_case_id": "case-c",
                "instruction": "Open venue details.",
                "generation_context": {
                    "target_platform_case_id": "case-c",
                    "target_case_in_graph": True,
                    "project_case_graph_updated_at": "2026-08-03T08:00:00.000Z",
                    "direct_parent_case_versions": [
                        {
                            "relation": "direct_parent",
                            "platform_case_id": "case-b",
                            "platform_case_version_id": "case-b-v3",
                            "version_number": 3,
                            "case_type": "playwright-ui",
                            "case_code": "B",
                            "name": "登录政务门户",
                            "description": "登录并进入政务门户。",
                            "precondition": "账号可用。",
                            "steps": [
                                {
                                    "id": "step-b-1",
                                    "action": "登录并进入政务门户",
                                    "expected_result": "政务门户首页出现",
                                }
                            ],
                            "source_content": source,
                            "source_content_sha256": hashlib.sha256(
                                source.encode("utf-8")
                            ).hexdigest(),
                            "runtime_content_sha256": "",
                            "playwright_shared_asset_id": "",
                            "created_at": "2026-08-03T07:00:00.000Z",
                        }
                    ],
                },
            }
        )

        parent = item.generation_context.direct_parent_case_versions[0]
        self.assertEqual("case-b-v3", parent.platform_case_version_id)
        self.assertEqual("政务门户首页出现", parent.steps[0].expected_result)
        self.assertEqual(source, parent.source_content)

    def test_planner_withholds_parent_source_and_generator_receives_it(self) -> None:
        rendered = render_platform_generation_context(_context(), include_source=False)

        self.assertIn("case-b-v3", rendered)
        self.assertIn("登录并进入政务门户", rendered)
        self.assertIn("peer prerequisite evidence", rendered)
        self.assertIn('"source_content_available": true', rendered)
        self.assertNotIn("INTERNAL_PARENT_SOURCE", rendered)

        task = TestTask(
            instruction="进入办酒场所并查看序号 7。",
            initial_url="https://portal.example.test",
            llm_provider="openai",
            llm_model="test",
        )
        prompt = _build_generator_message(
            task,
            "# Generator-Compatible Action Outline\n- 查看办酒场所序号 7",
            generation_context=render_platform_generation_context(
                _context(),
                include_source=True,
            ),
        )
        self.assertIn("Direct-Parent Case Versions", prompt)
        self.assertIn("case-b-v3", prompt)
        self.assertIn("INTERNAL_PARENT_SOURCE", prompt)
        self.assertNotIn(
            "The system will prepend verified setup Action DSL deterministically",
            prompt,
        )

    def test_generator_omits_large_helper_bundle_and_keeps_case_body(self) -> None:
        source = (
            "// Agent platform self-contained bundle\n"
            + ("const helperBefore = 'parent';\n" * 2_500)
            + "// HELPER_BUNDLE_MIDDLE_MUST_BE_OMITTED\n"
            + ("const helperAfter = 'parent';\n" * 2_500)
            + "// <platform-case-body>\n"
            + "test('parent', async ({ page }) => {\n"
            + "  await clickTextAndMaybeSwitchPage(page, 'Government Portal');\n"
            + "  await expectPageOrPanelContains(page, 'Workbench');\n"
            + "});\n"
        )
        rendered_context = render_platform_generation_context(
            _context(source=source),
            include_source=True,
        )
        task = TestTask(
            instruction="Open the target detail.",
            initial_url="https://portal.example.test",
            llm_provider="openai",
            llm_model="test",
        )

        prompt = _build_generator_message(
            task,
            "# Generator-Compatible Action Outline\n- Open the target detail",
            generation_context=rendered_context,
        )

        self.assertIn("Government Portal", prompt)
        self.assertIn("Workbench", prompt)
        self.assertNotIn("HELPER_BUNDLE_MIDDLE_MUST_BE_OMITTED", prompt)
        self.assertIn('"source_helper_bundle_omitted": true', prompt)
        self.assertLess(estimate_text_tokens(prompt), 30_000)

    def test_generator_compacts_large_parent_body_within_hard_budget(self) -> None:
        source = (
            "// Agent platform self-contained bundle\n"
            "// <platform-case-body>\n"
            + "const pinned = 'parent';\n" * 3_000
            + "test('parent', async ({ page }) => { await clickMenuItem(page, 'Orders'); });\n"
        )
        task = TestTask(
            instruction="Open the target detail.",
            initial_url="https://portal.example.test",
            llm_provider="openai",
            llm_model="test",
        )

        with patch.dict(
            "os.environ",
            {
                "GENERATOR_CONTEXT_TARGET_TOKENS": "8000",
                "GENERATOR_CONTEXT_HARD_TOKENS": "8000",
            },
            clear=False,
        ):
            prompt = _build_generator_message(
                task,
                "# Generator-Compatible Action Outline\n- Open the target detail",
                generation_context=render_platform_generation_context(
                    _context(source=source),
                    include_source=True,
                ),
            )
        self.assertIn("parent case body compacted", prompt)
        self.assertLess(estimate_text_tokens(prompt), 8_500)

    def test_recovers_executable_parent_route_from_agent_case_body(self) -> None:
        source = """// Agent platform self-contained bundle
const helperNoise = 'not part of the case';
// <platform-case-body>
test('parent', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: '{{username}}',
    password: '{{password}}',
    captcha: 'stale-parent-code',
  });
  activePage = await clickTextAndMaybeSwitchPage(activePage, "Government Portal");
  await expectPageOrPanelContains(activePage, "Workbench");
});
"""
        parent = _context(source=source).direct_parent_case_versions[0]

        action_dsl, note = extract_parent_setup_action_dsl(parent)
        plan = parse_action_plan_json(action_dsl)

        self.assertEqual(
            ["login_with_fields", "click_text", "expect_text_visible"],
            [step.action for step in plan.steps],
        )
        self.assertEqual("TEST_USERNAME", plan.steps[0].username_env)
        self.assertEqual("TEST_PASSWORD", plan.steps[0].password_env)
        self.assertEqual("TEST_CAPTCHA", plan.steps[0].captcha_env)
        self.assertIsNone(plan.steps[0].captcha)
        self.assertIn("3 route-safe", note)

        bundle = build_platform_prerequisite_bundle(_context(source=source))
        self.assertEqual("case-b-v3", bundle.setup_parent_version_id)
        self.assertEqual(3, bundle.setup_step_count)
        self.assertIn("replay", bundle.prepared_context)

    def test_recovers_parent_regex_checkpoints_in_original_order(self) -> None:
        source = r'''// Agent platform self-contained bundle
// <platform-case-body>
test('parent', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
  });
  await expectPageOrPanelContains(activePage, new RegExp("门户选择|请选择门户|选择门户|政务门户"));
  await clickMenuItem(activePage, "政务门户");
  await expect(activePage).toHaveURL(new RegExp("\\#/workbench/index"));
  await expectPageOrPanelContains(activePage, ["工作台", "应用入口"]);
  await takeEvidenceScreenshot(activePage, "parent-final.png");
});
'''
        parent = _context(source=source).direct_parent_case_versions[0]

        action_dsl, note = extract_parent_setup_action_dsl(parent)
        plan = parse_action_plan_json(action_dsl)

        self.assertEqual(
            [
                "login_with_fields",
                "expect_any_text_visible",
                "click_menu_item",
                "expect_url_contains",
                "expect_page_or_panel_contains",
            ],
            [step.action for step in plan.steps],
        )
        self.assertEqual(
            ["门户选择", "请选择门户", "选择门户", "政务门户"],
            plan.steps[1].texts,
        )
        self.assertEqual("#/workbench/index", plan.steps[3].text)
        self.assertIn("5 route-safe", note)

    def test_parent_setup_preserves_negative_checkpoint_and_stops_at_pagination(self) -> None:
        source = '''// Agent platform self-contained bundle
// <platform-case-body>
test('parent', async ({ page }) => {
  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
  });
  await expectPageOrPanelNotContains(activePage, ["Blocking error"]);
  await clickPaginationPage(activePage, 2);
  await clickMenuItem(activePage, "Must not become setup");
});
'''
        parent = _context(source=source).direct_parent_case_versions[0]

        action_dsl, note = extract_parent_setup_action_dsl(parent)
        plan = parse_action_plan_json(action_dsl)

        self.assertEqual(
            ["login_with_fields", "expect_text_not_visible"],
            [step.action for step in plan.steps],
        )
        self.assertEqual(["Blocking error"], plan.steps[1].texts)
        self.assertIn("2 route-safe", note)

    def test_source_hash_mismatch_is_rejected_at_mcp_schema_boundary(self) -> None:
        with self.assertRaises(ValidationError):
            _context(source="changed").model_copy(
                update={
                    "direct_parent_case_versions": [
                        PlatformDirectParentCaseVersion(
                            platform_case_id="case-b",
                            platform_case_version_id="case-b-v3",
                            version_number=3,
                            source_content="changed",
                            source_content_sha256="0" * 64,
                        )
                    ]
                }
            )

    def test_graph_binding_rejects_parent_versions_without_target_binding(self) -> None:
        parent = _context().direct_parent_case_versions[0]
        with self.assertRaises(ValidationError):
            PlatformGenerationContext(
                target_platform_case_id="case-c",
                target_case_in_graph=False,
                direct_parent_case_versions=[parent],
            )


if __name__ == "__main__":
    unittest.main()
