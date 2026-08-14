from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent import runner
from agent.browser_policy import browser_visibility_snapshot, effective_browser_headless, force_headed_enabled
from agent.mcp_client import build_playwright_mcp_config


class BrowserPolicyTests(unittest.TestCase):
    def test_external_headless_request_wins_over_agent_local_headed_default(self) -> None:
        with patch.dict("os.environ", {"AGENT_FORCE_HEADED": "true", "HEADLESS": "true"}, clear=False):
            self.assertTrue(force_headed_enabled())
            self.assertTrue(effective_browser_headless(True))
            with patch("agent.mcp_client.resolve_npx_command", return_value="npx"):
                args = build_playwright_mcp_config(headless=True)["playwright"]["args"]
            snapshot = browser_visibility_snapshot(True)
        self.assertIn("--headless", args)
        self.assertTrue(snapshot["browser_headless_requested"])
        self.assertTrue(snapshot["browser_headless_effective"])
        self.assertFalse(snapshot["browser_headed_effective"])
        self.assertFalse(snapshot["browser_force_headed"])

    def test_external_request_is_preserved_without_force_override(self) -> None:
        with patch.dict("os.environ", {"AGENT_FORCE_HEADED": "false", "HEADLESS": "false"}, clear=False):
            self.assertTrue(effective_browser_headless(True))
            with patch("agent.mcp_client.resolve_npx_command", return_value="npx"):
                args = build_playwright_mcp_config(headless=True)["playwright"]["args"]
        self.assertIn("--headless", args)

    def test_external_headed_request_wins_over_agent_local_headless_default(self) -> None:
        with patch.dict("os.environ", {"AGENT_FORCE_HEADED": "false", "HEADLESS": "true"}, clear=False):
            self.assertFalse(effective_browser_headless(False))
            with patch("agent.mcp_client.resolve_npx_command", return_value="npx"):
                args = build_playwright_mcp_config(headless=False)["playwright"]["args"]
            snapshot = browser_visibility_snapshot(False)
        self.assertNotIn("--headless", args)
        self.assertFalse(snapshot["browser_headless_requested"])
        self.assertFalse(snapshot["browser_headless_effective"])
        self.assertTrue(snapshot["browser_headed_effective"])

    def test_agent_local_default_is_used_only_when_request_is_omitted(self) -> None:
        with patch.dict("os.environ", {"AGENT_FORCE_HEADED": "true"}, clear=False):
            self.assertFalse(effective_browser_headless(None))
            snapshot = browser_visibility_snapshot(None)
        self.assertIsNone(snapshot["browser_headless_requested"])
        self.assertFalse(snapshot["browser_headless_effective"])
        self.assertTrue(snapshot["browser_force_headed"])

    def test_runner_used_by_generator_honors_external_headless_request(self) -> None:
        captured: dict[str, object] = {}

        def fake_subprocess(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["command"] = list(command)
            return subprocess.CompletedProcess(command, 0, stdout="1 passed", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            spec = root / "generated.spec.ts"
            spec.write_text("test", encoding="utf-8")
            with (
                patch.dict("os.environ", {"AGENT_FORCE_HEADED": "true", "HEADLESS": "true"}, clear=False),
                patch("agent.runner._validate_generated_code", return_value=None),
                patch("agent.runner.resolve_npx_command", return_value="npx"),
                patch("agent.runner._playwright_dependency_error", return_value=None),
                patch("agent.runner._write_generated_spec", return_value=spec),
                patch("agent.runner.TEST_RESULTS_DIR", root / "results"),
                patch("agent.runner._run_cancellable_subprocess", side_effect=fake_subprocess),
            ):
                result = runner.run_playwright_runner(
                    generated_code="import { test } from '@playwright/test'; test('x', async () => {});",
                    initial_url="https://example.test",
                    browser_headless=True,
                )

        self.assertTrue(result.success)
        command = captured["command"]
        self.assertNotIn("--headed", command)
        self.assertTrue(any("headless mode enabled by caller setting" in step for step in result.steps))

    def test_runner_honors_external_headed_request(self) -> None:
        captured: dict[str, object] = {}

        def fake_subprocess(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["command"] = list(command)
            return subprocess.CompletedProcess(command, 0, stdout="1 passed", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            spec = root / "generated.spec.ts"
            spec.write_text("test", encoding="utf-8")
            with (
                patch.dict("os.environ", {"AGENT_FORCE_HEADED": "false", "RUNNER_HEADED": "false"}, clear=False),
                patch("agent.runner._validate_generated_code", return_value=None),
                patch("agent.runner.resolve_npx_command", return_value="npx"),
                patch("agent.runner._playwright_dependency_error", return_value=None),
                patch("agent.runner._write_generated_spec", return_value=spec),
                patch("agent.runner.TEST_RESULTS_DIR", root / "results"),
                patch("agent.runner._run_cancellable_subprocess", side_effect=fake_subprocess),
            ):
                result = runner.run_playwright_runner(
                    generated_code="import { test } from '@playwright/test'; test('x', async () => {});",
                    initial_url="https://example.test",
                    browser_headless=False,
                )

        self.assertTrue(result.success)
        command = captured["command"]
        self.assertIn("--headed", command)
        self.assertTrue(any("headed mode enabled by caller setting" in step for step in result.steps))


if __name__ == "__main__":
    unittest.main()
