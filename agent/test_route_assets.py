from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent.route_assets as route_assets
from agent.route_assets import (
    AGENT_ROUTE_ASSET_REUSE_ENABLED,
    RouteNodeAsset,
    asset_path_for,
    compose_asset_action_dsl,
    compose_asset_context_markdown,
    compose_asset_plan_markdown,
    list_route_assets,
    load_route_asset,
    match_route_assets,
    render_asset_generated_code,
    route_asset_id_for,
    route_asset_library_snapshot,
    save_route_asset,
    write_route_asset_library_index,
)


class RouteAssetsCompatibilityTest(unittest.TestCase):
    """The platform owns prerequisite reuse; Agent route assets are no-ops."""

    def test_reuse_is_disabled_and_snapshot_names_platform_source(self) -> None:
        snapshot = route_asset_library_snapshot("https://example.test/app")

        self.assertFalse(AGENT_ROUTE_ASSET_REUSE_ENABLED)
        self.assertFalse(snapshot["enabled"])
        self.assertEqual("platform_generation_context", snapshot["source"])
        self.assertEqual([], snapshot["assets"])
        self.assertEqual([], snapshot["chains"])

    def test_legacy_save_normalizes_identity_without_writing_or_loading(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            route_assets, "ROUTE_ASSETS_DIR", Path(temp_dir)
        ):
            saved = save_route_asset(
                RouteNodeAsset(
                    title="登录到门户",
                    instruction="登录并进入门户",
                    initial_url="https://Example.Test/login",
                )
            )
            path = asset_path_for(saved.asset_id)

            self.assertTrue(saved.asset_id.startswith("asset_"))
            self.assertEqual("https://example.test/login", saved.normalized_url)
            self.assertFalse(path.exists())
            self.assertIsNone(load_route_asset(saved.asset_id))
            self.assertEqual([], list_route_assets())
            self.assertEqual([], list(Path(temp_dir).iterdir()))

    def test_old_match_and_composition_apis_fail_closed(self) -> None:
        self.assertEqual(
            [],
            match_route_assets(
                "https://example.test/app",
                "进入订单管理",
                allow_same_origin=True,
                intent_instruction="进入订单管理",
            ),
        )
        self.assertEqual("", compose_asset_plan_markdown(["asset_000000000000"]))
        self.assertEqual("", compose_asset_context_markdown(["asset_000000000000"]))
        self.assertEqual("", compose_asset_action_dsl(["asset_000000000000"]))
        self.assertEqual(
            "",
            render_asset_generated_code(
                ["asset_000000000000"],
                instruction="进入订单管理",
                initial_url="https://example.test/app",
            ),
        )

    def test_library_index_path_is_compatibility_only_and_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            route_assets, "ROUTE_ASSETS_DIR", Path(temp_dir)
        ):
            index_path = write_route_asset_library_index()

            self.assertEqual(Path(temp_dir) / "asset_library.json", index_path)
            self.assertFalse(index_path.exists())
            self.assertEqual([], list(Path(temp_dir).iterdir()))

    def test_legacy_asset_id_is_stable_but_not_a_persistence_key(self) -> None:
        first = route_asset_id_for(
            "https://example.test/app",
            "订单入口",
            "进入订单管理",
            "订单页",
        )
        second = route_asset_id_for(
            "https://example.test/app",
            "订单入口",
            "进入订单管理",
            "订单页",
        )

        self.assertEqual(first, second)
        self.assertFalse(asset_path_for(first).exists())


if __name__ == "__main__":
    unittest.main()
