import unittest

from agent.graph import _blocked_planner_print_tool_call, _snapshot_state_fingerprint


class PlannerPrintGuardTests(unittest.TestCase):
    def test_blocks_final_print_click(self) -> None:
        reason = _blocked_planner_print_tool_call(
            "browser_click",
            {"element": "出票并打印", "ref": "e42"},
        )

        self.assertIsNotNone(reason)
        self.assertIn("blocked", reason or "")

    def test_allows_non_print_click(self) -> None:
        reason = _blocked_planner_print_tool_call(
            "browser_click",
            {"element": "订单列表", "ref": "e17"},
        )

        self.assertIsNone(reason)

    def test_snapshot_fingerprint_ignores_ephemeral_refs_but_not_page_state(self) -> None:
        first = "- heading 'Order details' [ref=e17]\n- button 'Confirm' [ref=e42]"
        same_state = "- heading 'Order details' [ref=e99]\n- button 'Confirm' [ref=e105]"
        changed_state = "- heading 'Payment complete' [ref=e99]\n- button 'Return' [ref=e105]"

        self.assertEqual(
            _snapshot_state_fingerprint(first),
            _snapshot_state_fingerprint(same_state),
        )
        self.assertNotEqual(
            _snapshot_state_fingerprint(first),
            _snapshot_state_fingerprint(changed_state),
        )


if __name__ == "__main__":
    unittest.main()
