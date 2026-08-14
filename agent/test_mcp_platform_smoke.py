from __future__ import annotations

import unittest

from scripts.mcp_platform_smoke import _job_test_pass_error


class McpPlatformSmokeTests(unittest.TestCase):
    def test_runner_command_accepts_only_completed_passing_test_result(self) -> None:
        self.assertEqual(
            "",
            _job_test_pass_error(
                {"status": "completed", "result": {"success": True, "summary": "PASS"}},
                command="runner",
            ),
        )

    def test_runner_command_rejects_completed_failed_test_result(self) -> None:
        error = _job_test_pass_error(
            {"status": "completed", "result": {"success": False, "summary": "Runner failed"}},
            command="runner",
        )

        self.assertIn("completed", error)
        self.assertIn("did not pass", error)
        self.assertIn("Runner failed", error)

    def test_full_run_command_rejects_failed_job_status(self) -> None:
        error = _job_test_pass_error(
            {"status": "failed", "error": "orchestration crashed"},
            command="full-run",
        )

        self.assertIn("status failed", error)
