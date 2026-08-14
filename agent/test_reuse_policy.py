"""Regression tests for platform-owned prerequisite reuse."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import cases, route_assets
from agent.orchestrator import run_case_adapter_agent
from agent.service import AgentService
from agent.service_schemas import RouteAssetArtifactsRequest


class PlatformReusePolicyTests(unittest.TestCase):
    def test_local_case_compatibility_surface_never_writes_or_reads_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(cases, "CASES_DIR", Path(temp_dir)):
                artifact = cases.save_case(
                    initial_url="https://example.test",
                    instruction="open the page",
                    plan_markdown="# plan",
                    generated_code="test('x', async () => {});",
                )
                self.assertFalse(artifact.exists)
                self.assertEqual([], cases.list_cases_for_url("https://example.test"))
                self.assertEqual([], cases.find_similar_cases("https://example.test", "open the page"))
                self.assertEqual([], list(Path(temp_dir).iterdir()))

    def test_route_asset_operations_are_noops_and_do_not_use_library(self) -> None:
        asset = route_assets.RouteNodeAsset(title="login", instruction="log in")
        self.assertEqual([], route_assets.match_route_assets("https://example.test", "log in"))
        self.assertEqual([], route_assets.list_route_assets("https://example.test"))
        self.assertIsNone(route_assets.load_route_asset("asset_000000000000"))
        self.assertEqual([], route_assets.expand_route_asset_chain(["asset_000000000000"]))
        self.assertEqual("", route_assets.compose_asset_action_dsl([asset.asset_id]))
        self.assertEqual("", route_assets.render_asset_generated_code([asset.asset_id], instruction="log in"))
        saved = route_assets.save_route_asset(asset)
        self.assertEqual(saved.title, asset.title)

    def test_service_route_asset_endpoint_points_to_platform_context(self) -> None:
        service = AgentService(recover_persisted_jobs=False)
        response = service.resolve_route_asset_artifacts(
            RouteAssetArtifactsRequest(
                case_id="platform_case",
                instruction="open the workbench",
            )
        )
        self.assertEqual("none", response.source)
        self.assertFalse(response.can_run_runner)
        self.assertIn("generation_context", response.next_step)

    def test_smart_adapter_is_disabled_without_model_invocation(self) -> None:
        result = __import__("asyncio").run(
            run_case_adapter_agent(
                instruction="open the page",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
                source_instruction="old",
                source_plan_markdown="# old",
                source_generated_code="",
            )
        )
        self.assertFalse(result.success)
        self.assertTrue((result.error or "").startswith("CASE_REUSE_DISABLED"))


if __name__ == "__main__":
    unittest.main()
