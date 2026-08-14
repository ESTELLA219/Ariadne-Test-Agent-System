"""Compatibility types for the removed Agent-owned route-asset system.

Prerequisite reuse is owned by the external test platform and arrives as
immutable ``generation_context``.  This module intentionally contains no local
asset storage, matching, promotion, validation, or DSL composition.  The
small compatibility surface prevents old persisted suite payloads and clients
from breaking while making every old operation a safe no-op.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .case_identity import normalize_instruction, normalize_url
from .paths import PROJECT_ROOT
from .schemas import RouteCheckpoint, RouteFragment, TestCaseDraft, TestSuiteDraft


def _route_assets_root() -> Path:
    configured = os.getenv("AGENT_ROUTE_ASSETS_ROOT", "").strip()
    path = Path(configured).expanduser() if configured else PROJECT_ROOT / "route_assets"
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


ROUTE_ASSETS_DIR = _route_assets_root()
AGENT_ROUTE_ASSET_REUSE_ENABLED = False
REUSABLE_ROUTE_STATUSES = {"runner_passed", "saved_verified", "verified"}
AUTO_ROUTE_ASSET_MIN_SCORE = 0.4
ROUTE_ASSET_HEALTHY = "healthy"
ROUTE_ASSET_VALIDATION_FAILED = "validation_failed"


class RouteNodeAsset(BaseModel):
    """Legacy shape accepted only for migration/serialization compatibility."""

    asset_id: str = ""
    title: str
    instruction: str
    initial_url: str | None = None
    normalized_url: str = ""
    status: Literal["active", "archived"] = "active"
    depends_on_assets: list[str] = Field(default_factory=list)
    source_suite_id: str = ""
    source_route_id: str = ""
    source_route_chain: list[str] = Field(default_factory=list)
    start: str = ""
    end: str = ""
    checkpoint: RouteCheckpoint = Field(default_factory=RouteCheckpoint)
    plan_markdown: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    generated_code_origin: str = ""
    storage_state: str = ""
    runner_run_dir: str = ""
    tags: list[str] = Field(default_factory=list)
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    last_used_at: str = ""
    use_count: int = 0
    health: Literal["healthy", "validation_failed"] = ROUTE_ASSET_HEALTHY
    health_reason: str = ""
    health_last_checked_at: str = ""
    health_last_failed_at: str = ""
    health_last_failed_job_id: str = ""
    health_failure_count: int = 0

    @field_validator("title", "instruction")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Route node asset title and instruction cannot be empty.")
        return cleaned


@dataclass(frozen=True)
class RouteAssetMatch:
    asset: RouteNodeAsset
    score: float
    reason: str


def route_asset_id_for(
    initial_url: str | None,
    title: str,
    instruction: str,
    end: str = "",
    *,
    source_suite_id: str = "",
    source_route_id: str = "",
) -> str:
    key: dict[str, str] = {
        "target_url": normalize_url(initial_url),
        "title": normalize_instruction(title),
        "instruction": normalize_instruction(instruction),
        "end": normalize_instruction(end),
    }
    if source_suite_id and source_route_id:
        key["source_suite_id"] = source_suite_id
        key["source_route_id"] = source_route_id
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return f"asset_{digest[:12]}"


def asset_path_for(asset_id: str) -> Path:
    if not asset_id.startswith("asset_") or len(asset_id) != 18:
        raise ValueError(f"Invalid route asset id: {asset_id}")
    return ROUTE_ASSETS_DIR / f"{asset_id}.json"


def route_asset_library_index_path() -> Path:
    return ROUTE_ASSETS_DIR / "asset_library.json"


def save_route_asset(asset: RouteNodeAsset) -> RouteNodeAsset:
    """Return a normalized legacy value without writing it to disk."""

    payload = asset.model_dump()
    payload["asset_id"] = payload.get("asset_id") or route_asset_id_for(
        asset.initial_url,
        asset.title,
        asset.instruction,
        asset.end,
        source_suite_id=asset.source_suite_id,
        source_route_id=asset.source_route_id,
    )
    payload["normalized_url"] = normalize_url(asset.initial_url)
    return RouteNodeAsset.model_validate(payload)


def load_route_asset(asset_id: str) -> None:
    return None


def list_route_assets(initial_url: str | None = None, *, include_archived: bool = False) -> list[RouteNodeAsset]:
    return []


def route_asset_library_snapshot(
    initial_url: str | None = None,
    *,
    include_archived: bool = True,
) -> dict[str, Any]:
    return {
        "enabled": False,
        "source": "platform_generation_context",
        "asset_count": 0,
        "active_asset_count": 0,
        "assets": [],
        "active_assets": [],
        "healthy_active_assets": [],
        "unhealthy_active_assets": [],
        "edges": [],
        "roots": [],
        "leaves": [],
        "root_asset_ids": [],
        "leaf_asset_ids": [],
        "chains": [],
        "missing_dependency_ids": [],
    }


def write_route_asset_library_index() -> Path:
    """Return the former path for callers that only report artifact refs."""

    return route_asset_library_index_path()


def archive_route_asset(asset_id: str) -> None:
    return None


def route_asset_is_healthy(asset: RouteNodeAsset) -> bool:
    return asset.health != ROUTE_ASSET_VALIDATION_FAILED


def route_asset_health_issue(asset: RouteNodeAsset) -> str:
    return ""


def route_asset_chain_health_issue(assets: list[RouteNodeAsset]) -> str:
    return ""


def mark_route_asset_validation_failed(asset_id: str, *, reason: str, job_id: str = "") -> None:
    return None


def mark_route_asset_validation_passed(asset_id: str) -> None:
    return None


def promote_route_fragment_to_asset(
    suite: TestSuiteDraft,
    route: RouteFragment,
    *,
    initial_url: str | None = None,
) -> None:
    return None


def promote_passed_routes_from_suite(
    suite: TestSuiteDraft,
    *,
    initial_url: str | None = None,
) -> list[RouteNodeAsset]:
    return []


def route_asset_node_anchors(asset: RouteNodeAsset) -> list[str]:
    return []


def route_asset_intent_conflict(asset: RouteNodeAsset, goal_instruction: str) -> str:
    return ""


def route_asset_chain_intent_conflict(assets: list[RouteNodeAsset], goal_instruction: str) -> str:
    return ""


def route_asset_auth_strategies(asset: RouteNodeAsset) -> set[str]:
    return set()


def instruction_auth_strategies(instruction: str) -> set[str]:
    return set()


def route_asset_auth_conflict(asset: RouteNodeAsset, instruction: str) -> str:
    return ""


def route_asset_chain_auth_conflict(assets: list[RouteNodeAsset], instruction: str) -> str:
    return ""


def route_asset_same_origin(asset: RouteNodeAsset, initial_url: str | None) -> bool:
    return False


def route_asset_url_conflict(
    asset: RouteNodeAsset,
    initial_url: str | None,
    *,
    allow_same_origin: bool = False,
) -> str:
    return ""


def route_asset_chain_url_conflict(
    assets: list[RouteNodeAsset],
    initial_url: str | None,
    *,
    allow_same_origin: bool = False,
) -> str:
    return ""


def expand_route_asset_chain(asset_ids: list[str]) -> list[RouteNodeAsset]:
    return []


def compose_asset_context_markdown(asset_ids: list[str]) -> str:
    return ""


def compose_asset_plan_markdown(asset_ids: list[str]) -> str:
    return ""


def compose_asset_action_dsl(asset_ids: list[str]) -> str:
    return ""


def render_asset_generated_code(
    asset_ids: list[str],
    *,
    instruction: str,
    initial_url: str | None = None,
) -> str:
    return ""


def mark_route_assets_used(asset_ids: list[str]) -> None:
    return None


def match_route_assets(
    initial_url: str | None,
    instruction: str,
    *,
    limit: int = 5,
    auth_instruction: str = "",
    include_unhealthy: bool = False,
    excluded_asset_ids: list[str] | None = None,
    allow_same_origin: bool = False,
    ignore_auth_conflict: bool = False,
    intent_instruction: str = "",
) -> list[RouteAssetMatch]:
    return []


def apply_route_asset_matches_to_suite(
    suite: TestSuiteDraft,
    *,
    limit_per_item: int = 1,
    min_score: float = AUTO_ROUTE_ASSET_MIN_SCORE,
) -> tuple[TestSuiteDraft, list[str]]:
    return suite, []


def route_asset_ids_for_route(suite: TestSuiteDraft | None, route_id: str) -> list[str]:
    return []


def route_asset_ids_for_draft(
    suite: TestSuiteDraft | None,
    draft_or_id: TestCaseDraft | str,
) -> list[str]:
    return []
