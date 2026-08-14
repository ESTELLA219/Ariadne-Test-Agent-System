import tempfile
import unittest
from pathlib import Path

from agent import case_drafts
from agent.schemas import RouteFragment, TestCaseDraft, TestSuiteDraft


class CaseDraftStatusTests(unittest.TestCase):
    def test_update_draft_status_records_verified_case(self) -> None:
        original_dir = case_drafts.CASE_DRAFTS_DIR
        with tempfile.TemporaryDirectory() as tmp_dir:
            case_drafts.CASE_DRAFTS_DIR = Path(tmp_dir)
            try:
                suite = TestSuiteDraft(
                    source_requirement="smoke suite",
                    initial_url="https://example.test",
                    drafts=[
                        TestCaseDraft(
                            title="Open dashboard",
                            instruction="Open dashboard and verify title.",
                            success_criteria=["Dashboard title is visible."],
                            status="approved",
                        )
                    ],
                )
                saved = case_drafts.save_suite_draft(suite)
                draft_id = saved.drafts[0].draft_id

                updated = case_drafts.update_draft_status(
                    suite_id=saved.suite_id,
                    draft_id=draft_id,
                    status="saved_verified",
                    verified_case_id="case_1234567890abcdef",
                    runner_run_dir="runs/example-runner",
                )

                self.assertIsNotNone(updated)
                refreshed = case_drafts.load_suite_by_id(saved.suite_id)
                self.assertIsNotNone(refreshed)
                draft = refreshed.drafts[0]
                self.assertEqual("saved_verified", draft.status)
                self.assertEqual("case_1234567890abcdef", draft.verified_case_id)
                self.assertIn("case_1234567890abcdef", draft.related_verified_case_ids)
                self.assertEqual("runs/example-runner", draft.runner_run_dir)
            finally:
                case_drafts.CASE_DRAFTS_DIR = original_dir

    def test_route_fragment_ids_and_draft_dependencies_are_saved(self) -> None:
        original_dir = case_drafts.CASE_DRAFTS_DIR
        with tempfile.TemporaryDirectory() as tmp_dir:
            case_drafts.CASE_DRAFTS_DIR = Path(tmp_dir)
            try:
                suite = TestSuiteDraft(
                    source_requirement="suite with setup",
                    initial_url="https://example.test",
                    route_fragments=[
                        RouteFragment(
                            title="Open admin portal",
                            instruction="Log in and open the admin portal.",
                            end="admin_portal",
                        ),
                        RouteFragment(
                            title="Open reports area",
                            instruction="Open the reports area from the admin portal.",
                            start="workbench",
                            end="reports_area",
                        ),
                    ],
                    drafts=[
                        TestCaseDraft(
                            title="Open reports",
                            instruction="Open reports from the admin portal.",
                            depends_on_route="Open admin portal",
                            success_criteria=["Reports page is visible."],
                        )
                    ],
                )

                saved = case_drafts.save_suite_draft(suite)
                self.assertEqual(2, len(saved.route_fragments))
                route_id = saved.route_fragments[0].route_id
                child_route_id = saved.route_fragments[1].route_id
                self.assertTrue(route_id.startswith("route_"))
                self.assertEqual(route_id, saved.route_fragments[1].depends_on_route)
                self.assertEqual(route_id, saved.drafts[0].depends_on_route)

                updated = case_drafts.update_route_fragment(
                    suite_id=saved.suite_id,
                    route_id=child_route_id,
                    status="runner_passed",
                    plan_markdown="# route plan",
                    action_dsl='{"steps":[{"action":"click_text","text":"Admin"}]}',
                    generated_code="import { test } from '@playwright/test';",
                    runner_run_dir="runs/route-runner",
                )

                self.assertIsNotNone(updated)
                refreshed = case_drafts.load_suite_by_id(saved.suite_id)
                self.assertIsNotNone(refreshed)
                route = refreshed.route_fragments[1]
                self.assertEqual("runner_passed", route.status)
                self.assertEqual("# route plan", route.plan_markdown)
                self.assertIn("click_text", route.action_dsl)
                self.assertEqual("runs/route-runner", route.runner_run_dir)
            finally:
                case_drafts.CASE_DRAFTS_DIR = original_dir

    def test_route_pass_marks_checkpoint_drafts_as_covered_without_covering_deeper_cases(self) -> None:
        original_dir = case_drafts.CASE_DRAFTS_DIR
        with tempfile.TemporaryDirectory() as tmp_dir:
            case_drafts.CASE_DRAFTS_DIR = Path(tmp_dir)
            try:
                suite = TestSuiteDraft(
                    source_requirement="P0 smoke suite",
                    initial_url="https://example.test",
                    route_fragments=[
                        RouteFragment(
                            route_id="login_and_portal_selection",
                            title="Login and select portal",
                            instruction="Log in and enter the government portal workbench.",
                            end="government workbench loaded",
                            checkpoint={"visible_texts": ["Government Portal", "Workbench"]},
                            status="runner_passed",
                        ),
                        RouteFragment(
                            route_id="workbench_entry",
                            title="Open Agriculture Service > Information Service",
                            instruction="From the workbench quick entry, open Agriculture Service then Information Service.",
                            depends_on_route="login_and_portal_selection",
                            end="Information Service page loaded",
                            checkpoint={"visible_texts": ["Information Service", "Agriculture Service"]},
                            status="runner_passed",
                        ),
                    ],
                    drafts=[
                        TestCaseDraft(
                            title="Login government portal home",
                            instruction="Verify the government portal workbench home page is loaded.",
                            success_criteria=["Workbench title is visible."],
                            status="approved",
                        ),
                        TestCaseDraft(
                            title="Verify workbench quick entry",
                            instruction="Click Agriculture Service from the workbench and verify Information Service opens.",
                            depends_on_route="login_and_portal_selection",
                            success_criteria=["Information Service page is visible."],
                            status="approved",
                        ),
                        TestCaseDraft(
                            title="Verify Information Service page layout",
                            instruction="After entering Information Service, verify the target page layout is visible.",
                            depends_on_route="workbench_entry",
                            starts_from="Information Service page loaded",
                            success_criteria=["Information Service title is visible."],
                            status="approved",
                        ),
                        TestCaseDraft(
                            title="Verify published information list loads",
                            instruction="On Information Service, verify the agriculture information publish list loads.",
                            depends_on_route="workbench_entry",
                            success_criteria=["At least one list record is visible."],
                            status="approved",
                        ),
                        TestCaseDraft(
                            title="Verify list item detail",
                            instruction="Click a list item and verify the detail page loads.",
                            depends_on_route="workbench_entry",
                            success_criteria=["Detail content is visible."],
                            status="approved",
                        ),
                    ],
                )

                saved = case_drafts.save_suite_draft(suite)
                updated, covered_ids = case_drafts.mark_route_covered_drafts(
                    suite_id=saved.suite_id,
                    route_id="workbench_entry",
                    runner_run_dir="runs/workbench-entry",
                )

                self.assertIsNotNone(updated)
                statuses = {draft.title: draft.status for draft in updated.drafts}
                covered_by = {draft.title: draft.covered_by_route for draft in updated.drafts}
                self.assertEqual(3, len(covered_ids))
                self.assertEqual("route_covered", statuses["Login government portal home"])
                self.assertEqual("route_covered", statuses["Verify workbench quick entry"])
                self.assertEqual("route_covered", statuses["Verify Information Service page layout"])
                self.assertEqual("login_and_portal_selection", covered_by["Login government portal home"])
                self.assertEqual("workbench_entry", covered_by["Verify workbench quick entry"])
                self.assertEqual("workbench_entry", covered_by["Verify Information Service page layout"])
                self.assertEqual("approved", statuses["Verify published information list loads"])
                self.assertEqual("approved", statuses["Verify list item detail"])
            finally:
                case_drafts.CASE_DRAFTS_DIR = original_dir

    def test_passed_route_coverage_refresh_restores_loaded_checkpoint_draft(self) -> None:
        original_dir = case_drafts.CASE_DRAFTS_DIR
        with tempfile.TemporaryDirectory() as tmp_dir:
            case_drafts.CASE_DRAFTS_DIR = Path(tmp_dir)
            try:
                suite = TestSuiteDraft(
                    source_requirement="existing suite",
                    initial_url="https://example.test",
                    route_fragments=[
                        RouteFragment(
                            route_id="login_and_portal_selection",
                            title="Login and select portal",
                            instruction="Log in and enter the workbench.",
                            end="Workbench page loaded",
                            checkpoint={"visible_texts": ["Workbench"]},
                            status="runner_passed",
                            runner_run_dir="runs/login-pass",
                        ),
                        RouteFragment(
                            route_id="workbench_entry",
                            title="Open Information Service",
                            instruction="Open Information Service from the workbench.",
                            depends_on_route="login_and_portal_selection",
                            end="Information Service page loaded",
                            checkpoint={"visible_texts": ["Information Service"]},
                            status="runner_passed",
                            runner_run_dir="runs/route-pass",
                        ),
                    ],
                    drafts=[
                        TestCaseDraft(
                            title="Verify Information Service page layout",
                            instruction="Verify Information Service page layout is visible.",
                            depends_on_route="workbench_entry",
                            starts_from="Information Service page loaded",
                            success_criteria=["Information Service title is visible."],
                            status="loaded",
                        ),
                    ],
                )
                saved = case_drafts.save_suite_draft(suite)

                updated, covered_ids = case_drafts.mark_passed_route_covered_drafts(suite_id=saved.suite_id)

                self.assertEqual([saved.drafts[0].draft_id], covered_ids)
                draft = updated.drafts[0]
                self.assertEqual("route_covered", draft.status)
                self.assertEqual("workbench_entry", draft.covered_by_route)
                self.assertEqual("runs/route-pass", draft.runner_run_dir)
            finally:
                case_drafts.CASE_DRAFTS_DIR = original_dir

    def test_refund_draft_infers_purchase_draft_dependency(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="ticket flow",
            initial_url="https://example.test",
            drafts=[
                TestCaseDraft(
                    title="Purchase ticket",
                    instruction="Select a ticket and complete purchase and issue ticket.",
                    success_criteria=["Ticket order is created."],
                ),
                TestCaseDraft(
                    title="Refund ticket",
                    instruction="Open order list and refund the purchased ticket.",
                    success_criteria=["Refund succeeds."],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)

        self.assertEqual([saved.drafts[0].draft_id], saved.drafts[1].depends_on_drafts)

    def test_refunded_detail_depends_on_refund_case_and_keeps_purchase_chain(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="ticket lifecycle",
            initial_url="https://example.test",
            drafts=[
                TestCaseDraft(
                    title="Purchase ticket",
                    instruction="Select a ticket and complete purchase and issue ticket.",
                    success_criteria=["Ticket order is created."],
                ),
                TestCaseDraft(
                    title="Refund ticket",
                    instruction="Open order list and submit refund for the purchased ticket.",
                    success_criteria=["Refund succeeds."],
                ),
                TestCaseDraft(
                    title="Verify refunded order detail",
                    instruction="Open order detail and verify it shows 已退款 and 退款成功.",
                    success_criteria=["Order detail shows refunded state."],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)

        self.assertEqual([saved.drafts[0].draft_id], saved.drafts[1].depends_on_drafts)
        self.assertEqual([saved.drafts[1].draft_id], saved.drafts[2].depends_on_drafts)
        self.assertIn("前置用例", "\n".join(saved.drafts[2].preconditions))

    def test_draft_route_dependency_and_precondition_are_inferred_from_shared_route(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="ticket smoke",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="login_and_portal",
                    title="Login and select portal",
                    instruction="Log in and select the government portal.",
                    end="government portal workbench",
                ),
                RouteFragment(
                    route_id="ticketing_page",
                    title="Open ticketing page",
                    instruction="From workbench, open 乡村文旅 > 现场售票.",
                    depends_on_route="login_and_portal",
                    end="现场售票页面",
                    checkpoint={"visible_texts": ["现场售票", "购票清单"]},
                ),
            ],
            drafts=[
                TestCaseDraft(
                    title="Purchase ticket",
                    instruction="在现场售票页面选择花海世界门票并出票。",
                    success_criteria=["购票清单显示门票。"],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)
        draft = saved.drafts[0]

        self.assertEqual("ticketing_page", draft.depends_on_route)
        self.assertIn("Open ticketing page", "\n".join(draft.preconditions))
        self.assertIn("Open ticketing page", draft.precondition)
        self.assertEqual("在现场售票页面选择花海世界门票并出票。", draft.steps[0].action)
        self.assertEqual("购票清单显示门票。", draft.steps[0].expectedResult)

    def test_default_execution_order_interleaves_state_changing_drafts_after_their_route(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="ticket lifecycle",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(
                    route_id="login_and_select_portal",
                    title="登录并选择门户",
                    instruction="登录并选择政务门户。",
                    end="政务门户",
                ),
                RouteFragment(
                    route_id="search_and_enter_rural_tourism",
                    title="进入乡村文旅",
                    instruction="搜索并进入乡村文旅。",
                    depends_on_route="login_and_select_portal",
                    end="乡村文旅",
                ),
                RouteFragment(
                    route_id="navigate_to_ticketing_page",
                    title="导航至现场售票页面",
                    instruction="点击票务下的现场售票。",
                    depends_on_route="search_and_enter_rural_tourism",
                    end="现场售票",
                ),
                RouteFragment(
                    route_id="navigate_to_orders_page",
                    title="导航至统一订单页面",
                    instruction="点击订单下的统一订单。",
                    depends_on_route="search_and_enter_rural_tourism",
                    end="统一订单",
                ),
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="draft_purchase_ticket",
                    title="购票流程验证",
                    instruction="在现场售票页面选择花海世界门票并出票。",
                    depends_on_route="navigate_to_ticketing_page",
                    success_criteria=["购票成功。"],
                ),
                TestCaseDraft(
                    draft_id="draft_refund_ticket",
                    title="退票流程验证",
                    instruction="在统一订单页面找到刚购入的票并退票。",
                    depends_on_route="navigate_to_orders_page",
                    depends_on_drafts=["draft_purchase_ticket"],
                    success_criteria=["退票成功。"],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)
        order = {
            ("route", route.route_id): route.execution_order
            for route in saved.route_fragments
        }
        order.update({("draft", draft.draft_id): draft.execution_order for draft in saved.drafts})

        self.assertLess(order[("route", "navigate_to_ticketing_page")], order[("draft", "draft_purchase_ticket")])
        self.assertLess(order[("draft", "draft_purchase_ticket")], order[("route", "navigate_to_orders_page")])
        self.assertLess(order[("route", "navigate_to_orders_page")], order[("draft", "draft_refund_ticket")])

    def test_partial_architect_order_does_not_push_purchase_behind_orders_route(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="Ticket lifecycle.",
            initial_url="https://example.test",
            route_fragments=[
                RouteFragment(route_id="login", execution_order=1, title="Login", instruction="Login.", end="Home"),
                RouteFragment(route_id="search", execution_order=2, title="Search", instruction="Search module.", end="Module"),
                RouteFragment(route_id="ticketing", execution_order=3, title="Ticketing", instruction="Open ticketing.", end="Ticketing"),
                RouteFragment(route_id="orders", execution_order=4, title="Orders", instruction="Open orders.", end="Orders"),
            ],
            drafts=[
                TestCaseDraft(
                    draft_id="purchase",
                    title="Purchase",
                    instruction="Purchase a ticket.",
                    depends_on_route="ticketing",
                    success_criteria=["Ticket purchased."],
                ),
                TestCaseDraft(
                    draft_id="refund",
                    title="Refund",
                    instruction="Refund the purchased ticket.",
                    depends_on_route="orders",
                    depends_on_drafts=["purchase"],
                    success_criteria=["Ticket refunded."],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)
        order = {
            ("route", route.route_id): route.execution_order
            for route in saved.route_fragments
        }
        order.update({("draft", draft.draft_id): draft.execution_order for draft in saved.drafts})

        self.assertLess(order[("route", "ticketing")], order[("draft", "purchase")])
        self.assertLess(order[("draft", "purchase")], order[("route", "orders")])
        self.assertLess(order[("route", "orders")], order[("draft", "refund")])

    def test_draft_dependency_title_alias_is_resolved_to_id(self) -> None:
        suite = TestSuiteDraft(
            source_requirement="ticket flow",
            initial_url="https://example.test",
            drafts=[
                TestCaseDraft(
                    title="P0 purchase ticket",
                    instruction="Complete purchase.",
                    success_criteria=["Ticket order is created."],
                ),
                TestCaseDraft(
                    title="P0 refund ticket",
                    instruction="Refund the order.",
                    depends_on_drafts=["P0 purchase ticket"],
                    success_criteria=["Refund succeeds."],
                ),
            ],
        )

        saved = case_drafts.assign_draft_ids(suite)

        self.assertEqual([saved.drafts[0].draft_id], saved.drafts[1].depends_on_drafts)

    def test_legacy_runner_passed_route_coverage_loads_as_route_covered(self) -> None:
        draft = TestCaseDraft(
            title="Covered checkpoint",
            instruction="Verify a route endpoint.",
            covered_by_route="workbench_entry",
            runner_run_dir="runs/route-pass",
            status="runner_passed",
        )

        suite = case_drafts.assign_draft_ids(
            TestSuiteDraft(
                source_requirement="legacy suite",
                initial_url="https://example.test",
                drafts=[draft],
            )
        )

        self.assertEqual("route_covered", suite.drafts[0].status)


if __name__ == "__main__":
    unittest.main()
