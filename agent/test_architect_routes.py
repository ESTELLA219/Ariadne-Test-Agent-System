import unittest
from unittest.mock import patch

from agent.architect import (
    ARCHITECT_SYSTEM_PROMPT,
    _build_architect_message,
    _drop_route_checkpoint_duplicate_drafts,
    _parse_architect_payload,
    _save_architect_suite,
)
from agent.schemas import (
    RouteCheckpoint,
    RouteFragment,
    TestArchitectResult,
    TestCaseDraft,
    TestSuiteDraft,
    TestTask,
)


class ArchitectRouteDependencyTests(unittest.TestCase):
    def test_canonical_case_shape_preserves_multiple_steps_and_legacy_fields(self) -> None:
        task = TestTask(
            instruction="Cover the refund workflow.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        raw_output = """
        {
          "summary": "drafted",
          "drafts": [
            {
              "name": "Refund a paid order",
              "description": "Submit and verify a refund for a paid order.",
              "precondition": "A paid refundable order exists.",
              "steps": [
                {
                  "action": "Open the paid order detail.",
                  "expectedResult": "The refund action is available."
                },
                {
                  "action": "Submit the refund request.",
                  "expectedResult": "The order status changes to refund pending."
                }
              ]
            }
          ]
        }
        """

        _, _, drafts = _parse_architect_payload(raw_output, task)
        dumped = TestArchitectResult(
            success=True,
            suite=TestSuiteDraft(
                source_requirement=task.instruction,
                initial_url=task.initial_url,
                drafts=drafts,
            ),
        ).model_dump()
        case = dumped["suite"]["drafts"][0]

        self.assertEqual("Refund a paid order", case["name"])
        self.assertEqual("Submit and verify a refund for a paid order.", case["description"])
        self.assertEqual("A paid refundable order exists.", case["precondition"])
        self.assertEqual(
            [
                {
                    "action": "Open the paid order detail.",
                    "expectedResult": "The refund action is available.",
                },
                {
                    "action": "Submit the refund request.",
                    "expectedResult": "The order status changes to refund pending.",
                },
            ],
            case["steps"],
        )
        self.assertEqual(case["name"], case["title"])
        self.assertEqual(case["description"], case["instruction"])
        self.assertEqual([case["precondition"]], case["preconditions"])
        self.assertEqual(
            [step["expectedResult"] for step in case["steps"]],
            case["success_criteria"],
        )
        self.assertIn('"name": "short case title"', ARCHITECT_SYSTEM_PROMPT)
        self.assertIn('"expectedResult": "the observable result for this action"', ARCHITECT_SYSTEM_PROMPT)

    def test_legacy_case_shape_backfills_canonical_fields(self) -> None:
        task = TestTask(
            instruction="Cover checkout.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        raw_output = """
        {
          "summary": "drafted",
          "drafts": [
            {
              "title": "Guest checkout",
              "instruction": "Complete checkout as a guest.",
              "preconditions": ["A product is in the basket.", "Guest checkout is enabled."],
              "success_criteria": ["The order is created.", "A confirmation is visible."]
            }
          ]
        }
        """

        _, _, drafts = _parse_architect_payload(raw_output, task)
        case = drafts[0].model_dump()

        self.assertEqual("Guest checkout", case["name"])
        self.assertEqual("Complete checkout as a guest.", case["description"])
        self.assertEqual(
            "A product is in the basket.\nGuest checkout is enabled.",
            case["precondition"],
        )
        self.assertEqual(
            [
                {
                    "action": "Complete checkout as a guest.",
                    "expectedResult": "The order is created.\nA confirmation is visible.",
                }
            ],
            case["steps"],
        )

    def test_empty_canonical_precondition_falls_back_to_non_empty_legacy_preconditions(self) -> None:
        task = TestTask(
            instruction="Cover checkout.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        raw_output = """
        {
          "summary": "drafted",
          "drafts": [
            {
              "name": "Guest checkout",
              "description": "Complete checkout as a guest.",
              "precondition": "   ",
              "preconditions": ["A product is in the basket.", "Guest checkout is enabled."],
              "steps": [
                {
                  "action": "Submit the checkout form.",
                  "expectedResult": "The order is created."
                }
              ]
            }
          ]
        }
        """

        _, _, drafts = _parse_architect_payload(raw_output, task)

        self.assertEqual(
            ["A product is in the basket.", "Guest checkout is enabled."],
            drafts[0].preconditions,
        )
        self.assertEqual(
            "A product is in the basket.\nGuest checkout is enabled.",
            drafts[0].precondition,
        )

    def test_isolated_platform_context_skips_persistent_cases_and_route_assets(self) -> None:
        task = TestTask(
            instruction="Open the platform-owned page.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        suite = TestSuiteDraft(
            source_requirement=task.instruction,
            initial_url=task.initial_url,
            drafts=[
                TestCaseDraft(
                    title="Open page",
                    instruction="Open the platform-owned page.",
                    success_criteria=["The page is visible."],
                )
            ],
        )
        with patch(
            "agent.architect._existing_verified_case_context",
            side_effect=AssertionError("isolated context must not read Agent cases"),
        ):
            message = _build_architect_message(task, isolated_context=True)
        self.assertIn("Persistent Agent case reuse is disabled", message)

        with (
            patch("agent.architect.save_suite_draft", side_effect=lambda value, **_kwargs: value),
            patch("agent.architect.apply_route_asset_matches_to_suite") as match_assets,
        ):
            saved = _save_architect_suite(
                suite,
                provider_id="openai",
                model_name="test",
                isolated_context=True,
            )
        self.assertIs(saved, suite)
        match_assets.assert_not_called()

    def test_route_starting_from_workbench_infers_previous_route_dependency(self) -> None:
        task = TestTask(
            instruction="Smoke test portal navigation.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        raw_output = """
        {
          "summary": "drafted",
          "route_fragments": [
            {
              "title": "Login and select government portal",
              "instruction": "Log in and select the government portal.",
              "end": "government_portal_workbench"
            },
            {
              "title": "Open information service from workbench",
              "instruction": "From the workbench, open Agriculture Service > Information Service.",
              "start": "workbench",
              "end": "information_service"
            }
          ],
          "drafts": [
            {
              "title": "Open list",
              "instruction": "Open the information publish list.",
              "depends_on_route": "Open information service from workbench",
              "success_criteria": ["The list is visible."]
            }
          ]
        }
        """

        _, routes, _ = _parse_architect_payload(raw_output, task)

        self.assertEqual("Login and select government portal", routes[1].depends_on_route)

    def test_route_checkpoint_smoke_drafts_are_dropped_but_business_cases_remain(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="Ticketing flow.",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="login_and_select_portal",
                    title="Login and select government portal",
                    instruction="Log in and select the government portal.",
                    end="Government portal workbench",
                    checkpoint=RouteCheckpoint(visible_texts=["Workbench", "Product entry"]),
                ),
                RouteFragment(
                    route_id="search_and_enter_rural_tourism",
                    title="Search and enter rural tourism module",
                    instruction="Search and open the rural tourism module.",
                    depends_on_route="login_and_select_portal",
                    end="Rural tourism module",
                    checkpoint=RouteCheckpoint(visible_texts=["Rural tourism", "Business dashboard"]),
                ),
                RouteFragment(
                    route_id="navigate_to_ticketing",
                    title="Navigate to ticketing page",
                    instruction="Navigate to the onsite ticketing page.",
                    depends_on_route="search_and_enter_rural_tourism",
                    end="Ticketing page",
                    checkpoint=RouteCheckpoint(visible_texts=["Ticketing", "Onsite ticketing"]),
                ),
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="draft_purchase",
                    title="Purchase ticket success",
                    instruction="Purchase a Flower World ticket from the ticketing page.",
                    depends_on_route="navigate_to_ticketing",
                    success_criteria=["A ticket order is created."],
                ),
                TestCaseDraft(
                    draft_id="draft_refund",
                    title="Refund operation validation",
                    instruction="Refund the purchased ticket.",
                    depends_on_route="navigate_to_ticketing",
                    success_criteria=["Refund succeeds."],
                ),
                TestCaseDraft(
                    draft_id="draft_refunded_detail",
                    title="Refunded order detail validation",
                    instruction="Verify the refunded order detail.",
                    depends_on_route="navigate_to_ticketing",
                    success_criteria=["The detail shows refunded state."],
                ),
                TestCaseDraft(
                    draft_id="draft_login_smoke",
                    title="Login and portal selection Smoke check",
                    instruction="Verify the government portal workbench is visible.",
                    success_criteria=["Workbench is visible."],
                ),
                TestCaseDraft(
                    draft_id="draft_rural_smoke",
                    title="Rural tourism module entry Smoke check",
                    instruction="Verify the rural tourism module entry loads.",
                    depends_on_route="search_and_enter_rural_tourism",
                    success_criteria=["Business dashboard is visible."],
                ),
                TestCaseDraft(
                    draft_id="draft_ticketing_smoke",
                    title="Ticketing page Smoke check",
                    instruction="Verify the ticketing page loads.",
                    depends_on_route="navigate_to_ticketing",
                    success_criteria=["Onsite ticketing is visible."],
                ),
            ],
        )

        filtered, dropped = _drop_route_checkpoint_duplicate_drafts(suite)

        self.assertEqual(3, len(dropped))
        self.assertEqual(
            ["draft_purchase", "draft_refund", "draft_refunded_detail"],
            [draft.draft_id for draft in filtered.drafts],
        )


if __name__ == "__main__":
    unittest.main()
