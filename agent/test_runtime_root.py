from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent.runner import _configure_runner_proxy_env


class RuntimeRootTests(unittest.TestCase):
    def test_runner_disables_proxy_when_target_matches_no_proxy(self) -> None:
        env = {
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "localhost,127.0.0.1,::1",
        }

        _configure_runner_proxy_env(env, "http://127.0.0.1:9100")

        self.assertEqual("true", env["RUNNER_DISABLE_PROXY"])

    def test_runner_keeps_proxy_for_non_bypassed_target(self) -> None:
        env = {
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "localhost,127.0.0.1,::1",
        }

        _configure_runner_proxy_env(env, "https://example.com")

        self.assertNotIn("RUNNER_DISABLE_PROXY", env)

    def test_configured_runtime_root_moves_transient_outputs_but_keeps_global_nodes_durable(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_root = Path(temp_dir).resolve()
            script = """
import json
from agent import capabilities, case_drafts, cases, graph, route_assets, run_artifacts, runner, service_store
from agent.paths import PROJECT_ROOT, RUNTIME_ROOT
syntax_error = runner.validate_generated_code_syntax_for_runner(
    "import { test } from '@playwright/test'; "
    "import { dismissObstructiveOverlays } from '../helpers'; "
    "test('runtime root', async ({ page }) => { await dismissObstructiveOverlays(page); });"
)
print(json.dumps({
    'project_root': str(PROJECT_ROOT),
    'runtime_root': str(RUNTIME_ROOT),
    'paths': [
        str(capabilities.CAPABILITY_EVENTS_PATH),
        str(case_drafts.CASE_DRAFTS_DIR),
        str(cases.CASES_DIR),
        str(graph.RUNS_DIR),
        str(run_artifacts.RUNS_DIR),
        str(runner.GENERATED_TEST_DIR),
        str(runner.RUNTIME_HELPERS_DIR),
        str(runner.TEST_RESULTS_DIR),
        str(service_store.AGENT_STATE_DIR),
    ],
    'route_assets': str(route_assets.ROUTE_ASSETS_DIR),
    'playwright_config': str(runner.PLAYWRIGHT_CONFIG),
    'syntax_error': syntax_error,
}))
"""
            env = {
                **os.environ,
                "AGENT_RUNTIME_ROOT": str(runtime_root),
            }
            completed = subprocess.run(
                [sys.executable, "-c", script],
                cwd=project_root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            payload = json.loads(completed.stdout)

        self.assertEqual(str(runtime_root), payload["runtime_root"])
        self.assertTrue(
            all(Path(path).is_relative_to(runtime_root) for path in payload["paths"])
        )
        self.assertEqual(
            Path(payload["project_root"]) / "route_assets",
            Path(payload["route_assets"]),
        )
        self.assertTrue(
            Path(payload["playwright_config"]).is_relative_to(
                Path(payload["project_root"])
            )
        )
        self.assertIsNone(payload["syntax_error"])


if __name__ == "__main__":
    unittest.main()
