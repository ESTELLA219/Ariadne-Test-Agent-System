"""Deprecated compatibility surface for the removed local case cache.

Case ownership moved to the test platform.  The service still imports a few
identity names through this module in older clients, so the module remains as
a side-effect-free shim.  It never reads, writes, searches, or adapts local
case artifacts.  New code should import identity helpers from
``agent.case_identity`` directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .case_identity import case_id_for, case_key, normalize_instruction, normalize_url
from .paths import RUNTIME_ROOT


# Kept only so old callers can display/migrate the former location.  No code in
# this compatibility module creates or reads it.
CASES_DIR = RUNTIME_ROOT / "cases"


@dataclass(frozen=True)
class CaseArtifact:
    """Ephemeral compatibility value; it is never backed by local files."""

    case_id: str
    case_dir: Path
    metadata_path: Path
    plan_path: Path
    code_path: Path
    metadata: dict[str, Any]
    plan_markdown: str = ""
    generated_code: str = ""

    @property
    def exists(self) -> bool:
        return False

    @property
    def has_plan(self) -> bool:
        return False

    @property
    def has_code(self) -> bool:
        return False


@dataclass(frozen=True)
class SimilarCaseMatch:
    """Retained for import compatibility; no instances are produced."""

    artifact: CaseArtifact
    score: float = 0.0
    base_score: float = 0.0
    reason: str = ""
    adapted_plan_markdown: str = ""
    adapted_generated_code: str = ""
    changes: list[str] | None = None
    needs_model_adapter: bool = False


def _empty_artifact(initial_url: str | None, instruction: str) -> CaseArtifact:
    case_id = case_id_for(initial_url, instruction)
    case_dir = CASES_DIR / case_id
    return CaseArtifact(
        case_id=case_id,
        case_dir=case_dir,
        metadata={**case_key(initial_url, instruction), "storage": "platform-owned"},
        metadata_path=case_dir / "metadata.json",
        plan_path=case_dir / "plan.md",
        code_path=case_dir / "test.spec.ts",
    )


def load_case(initial_url: str | None, instruction: str) -> CaseArtifact:
    return _empty_artifact(initial_url, instruction)


def load_case_by_id(case_id: str) -> None:
    return None


def list_cases_for_url(initial_url: str | None) -> list[CaseArtifact]:
    return []


def find_similar_cases(
    initial_url: str | None,
    instruction: str,
    *,
    limit: int = 5,
    min_score: float = 0.72,
) -> list[SimilarCaseMatch]:
    return []


def save_case(
    *,
    initial_url: str | None,
    instruction: str,
    plan_markdown: str | None = None,
    generated_code: str | None = None,
    llm_provider: str = "",
    llm_model: str = "",
    status: str = "draft",
    extra_metadata: dict[str, Any] | None = None,
) -> CaseArtifact:
    """Return an ephemeral identity without persisting a case artifact."""

    return _empty_artifact(initial_url, instruction)


def save_verified_case_version(
    *,
    initial_url: str | None,
    instruction: str,
    plan_markdown: str,
    action_dsl: str,
    generated_code: str,
    runner_run_dir: str,
    repair_history: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compatibility response; verified artifacts belong to the platform."""

    return {
        "case_id": case_id_for(initial_url, instruction),
        "runner_verified": True,
        "storage": "platform-owned",
        "version_dir": "",
    }


def adapt_case_assets(
    *,
    source_instruction: str,
    target_instruction: str,
    plan_markdown: str,
    generated_code: str,
) -> dict[str, str | list[str]]:
    """Do not adapt saved assets; callers must run Planner -> Generator."""

    return {"plan_markdown": "", "generated_code": "", "changes": []}


def reusable_instruction_similarity(left: str, right: str) -> float:
    return 0.0
