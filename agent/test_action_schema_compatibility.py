from __future__ import annotations

import json
import unittest

from agent.action_models import ClickPaginationPage, ClickTableRowAction, MultiColumnRowMatch
from agent.action_schema import normalize_runtime_action_plan, parse_action_plan_json


class ActionSchemaCompatibilityTests(unittest.TestCase):
    def test_numbered_page_text_and_menu_clicks_use_pagination_helper(self) -> None:
        for action in ("click_text", "click_menu_item"):
            with self.subTest(action=action):
                plan = parse_action_plan_json(
                    json.dumps({"steps": [{"action": action, "text": "第 2 页"}]}, ensure_ascii=False)
                )

                normalized = normalize_runtime_action_plan(plan)

                self.assertIsInstance(normalized.steps[0], ClickPaginationPage)
                self.assertEqual(2, normalized.steps[0].page)

    def test_malformed_quoted_navigation_fragment_is_removed_before_runner(self) -> None:
        plan = parse_action_plan_json(
            json.dumps({
                "steps": [
                    {"action": "expect_text_visible", "text": "的“投诉建议"},
                    {"action": "expect_text_visible", "text": "投诉建议"},
                ]
            }, ensure_ascii=False)
        )

        normalized = normalize_runtime_action_plan(plan)

        self.assertEqual(["投诉建议"], [step.text for step in normalized.steps])
        self.assertIn("malformed parser-fragment", " ".join(normalized.notes))

    def test_existing_row_provenance_and_structured_postcondition_are_normalized(self) -> None:
        plan = parse_action_plan_json(
            """
            {
              "steps": [
                {
                  "action": "click_table_row_action",
                  "rowMatch": {
                    "type": "multi-column",
                    "conditions": [
                      {
                        "type": "column-value",
                        "column": "Serial",
                        "value": "7",
                        "valueSource": "planner-observed",
                        "evidenceRef": "fresh list snapshot"
                      },
                      {
                        "type": "column-value",
                        "column": "Venue name",
                        "value": "Test venue 2"
                      }
                    ]
                  },
                  "actionSemantic": "view-detail",
                  "postcondition": {
                    "type": "modal-or-panel-contains",
                    "texts": ["Test venue 2"]
                  }
                }
              ]
            }
            """
        )

        step = plan.steps[0]
        self.assertIsInstance(step, ClickTableRowAction)
        self.assertIsInstance(step.row_match, MultiColumnRowMatch)
        self.assertEqual("planner-observed", step.row_match.conditions[0].value_source)
        self.assertEqual("fresh list snapshot", step.row_match.conditions[0].evidence_ref)
        self.assertEqual(["Test venue 2"], step.postcondition_texts)

    def test_unknown_structured_postcondition_still_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            parse_action_plan_json(
                """
                {
                  "steps": [
                    {
                      "action": "click_table_row_action",
                      "rowMatch": {"type": "column-value", "column": "ID", "value": "7"},
                      "postcondition": {"type": "run-arbitrary-code", "texts": ["ok"]}
                    }
                  ]
                }
                """
            )


if __name__ == "__main__":
    unittest.main()
