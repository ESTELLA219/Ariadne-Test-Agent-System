"""Run-scoped, redacted Repair Episode export helpers.

This module deliberately does not persist, index, retrieve, or inject repair
history across runs. Durable repair knowledge belongs to the external platform
once a future platform contract exists.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Iterable
from urllib.parse import urlsplit

from .paths import PROJECT_ROOT
from .safety import redact_sensitive_text
from .schemas import (
    DslPatch,
    FailureTriageResult,
    HealerRunResult,
    HealingInput,
    HelperArgsPatch,
    RepairAttempt,
    RepairCapabilityCandidate,
    RepairEpisodeExport,
    RunnerResult,
    TsPatch,
)


def stable_text_hash(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def code_hash(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value or "").strip()
    return stable_text_hash(normalized) if normalized else ""


def _origin_hash(url: str) -> str:
    try:
        parsed = urlsplit(url or "")
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return stable_text_hash(f"{parsed.scheme.lower()}://{parsed.netloc.lower()}")


def _opaque_ref(value: str) -> str:
    return stable_text_hash(value)[:16] if value else ""


def _toolchain_hash() -> str:
    digest = hashlib.sha256()
    for relative in (
        "agent/action_codegen.py",
        "agent/action_models.py",
        "agent/action_schema.py",
        "tests/helpers/interaction.ts",
        "tests/helpers/menu.ts",
        "tests/helpers/table.ts",
    ):
        path = PROJECT_ROOT / relative
        digest.update(relative.encode("utf-8"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()


def _dsl_version(action_dsl: str) -> str:
    try:
        payload = json.loads(action_dsl or "{}")
    except json.JSONDecodeError:
        return "unknown"
    if not isinstance(payload, dict):
        return "unknown"
    return str(payload.get("schemaVersion") or payload.get("version") or "1")


def _failed_action_type(healing_input: HealingInput) -> str:
    step = healing_input.generated_artifacts.failed_dsl_action
    return str(step.get("action") or "") if isinstance(step, dict) else ""


def _patch_scope(
    healer: HealerRunResult,
    history: Iterable[RepairAttempt],
) -> str:
    if healer.patch_scope and healer.patch_scope != "NONE":
        return healer.patch_scope
    patches = list(healer.patches)
    if not patches:
        for attempt in history:
            patches.extend(attempt.patches)
    if any(isinstance(item, TsPatch) for item in patches):
        return "LOCAL_TS_PATCH"
    if any(isinstance(item, HelperArgsPatch) for item in patches):
        return "HELPER_ARGS_PATCH"
    if any(isinstance(item, DslPatch) for item in patches):
        return "DSL_PATCH"
    return "NONE"


def _generic_patch_details(
    healer: HealerRunResult,
    history: Iterable[RepairAttempt],
) -> tuple[list[str], list[str], list[str]]:
    patches = list(healer.patches)
    if not patches:
        for attempt in history:
            patches.extend(attempt.patches)
    summaries: list[str] = []
    changed_fields: set[str] = set()
    helper_names: set[str] = set()
    for patch in patches:
        if isinstance(patch, DslPatch):
            fields = sorted(str(key) for key in patch.changes)
            changed_fields.update(fields)
            summaries.append("dsl_patch:" + (",".join(fields) or "action"))
        elif isinstance(patch, HelperArgsPatch):
            fields = sorted(str(key) for key in patch.replace_args)
            changed_fields.update(fields)
            if patch.helper_name:
                helper_names.add(patch.helper_name)
            summaries.append(
                "helper_args_patch:"
                + (patch.helper_name or "helper")
                + ":"
                + (",".join(fields) or "args")
            )
        elif isinstance(patch, TsPatch):
            summaries.append("local_ts_patch:failed_step")
    return list(dict.fromkeys(summaries)), sorted(changed_fields), sorted(helper_names)


def _semantic_target_summary(healing_input: HealingInput) -> dict[str, object]:
    failed_step = healing_input.generated_artifacts.failed_dsl_action
    summary: dict[str, object] = {
        "actionType": _failed_action_type(healing_input),
        "failedStepIndex": healing_input.planner_context.failed_step_index,
        "candidateCount": len(healing_input.failure.candidates),
    }
    if isinstance(failed_step, dict):
        summary["fieldNames"] = sorted(str(key) for key in failed_step)
    target_types = sorted(
        {
            target.target_type
            for target in healing_input.requirement.explicit_targets
            if target.source != "planner"
        }
    )
    if target_types:
        summary["targetTypes"] = target_types
    return summary


def _strategy_summary(
    *,
    failure_type: str,
    failure_stage: str,
    action_type: str,
    patch_scope: str,
    changed_fields: list[str],
    helper_names: list[str],
) -> str:
    details: list[str] = []
    if changed_fields:
        details.append("fields=" + ",".join(changed_fields))
    if helper_names:
        details.append("helpers=" + ",".join(helper_names))
    suffix = "; " + "; ".join(details) if details else ""
    return redact_sensitive_text(
        f"Runner-verified {patch_scope} for {failure_type or 'UNKNOWN'} at "
        f"{failure_stage or 'runner'} on {action_type or 'unknown-action'}{suffix}."
    )


def build_repair_episode_export(
    *,
    healing_input: HealingInput | None,
    triage: FailureTriageResult | None,
    healer: HealerRunResult | None,
    runner: RunnerResult,
    repair_history: Iterable[RepairAttempt | dict[str, object]],
    before_code: str,
    after_code: str,
    action_dsl: str,
    initial_url: str,
    job_id: str = "",
    case_id: str = "",
) -> RepairEpisodeExport | None:
    """Create an Episode only after a structured repair passes Runner."""

    if not runner.success or healing_input is None or healer is None:
        return None
    if not healer.success or not healer.immutable_expectations_preserved:
        return None
    history = [
        item if isinstance(item, RepairAttempt) else RepairAttempt.model_validate(item)
        for item in repair_history
    ]
    if not any(item.runner_success is True for item in history):
        return None
    patch_scope = _patch_scope(healer, history)
    if patch_scope == "NONE":
        return None
    patch_summary, changed_fields, helper_names = _generic_patch_details(healer, history)
    before_hash = healer.before_code_hash or code_hash(before_code)
    after_hash = healer.after_code_hash or code_hash(after_code)
    if not before_hash or not after_hash or before_hash == after_hash:
        return None

    action_type = _failed_action_type(healing_input)
    compatibility = {
        "executionType": "playwright-ui",
        "dslSchemaVersion": _dsl_version(action_dsl),
        "toolchainHash": _toolchain_hash(),
        "siteOriginHash": _origin_hash(initial_url or healing_input.active_page.url),
    }
    candidate_key = json.dumps(
        {
            "failureType": healing_input.failure.type,
            "failureStage": healing_input.failure.stage,
            "triageCategory": triage.category if triage else "unknown",
            "actionType": action_type,
            "patchScope": patch_scope,
            "changedFields": changed_fields,
            "helperNames": helper_names,
            "compatibility": compatibility,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    candidate = RepairCapabilityCandidate(
        capabilityId="repair-cap-" + stable_text_hash(candidate_key)[:20],
        failureType=healing_input.failure.type,
        failureStage=healing_input.failure.stage,
        triageCategory=triage.category if triage else "unknown",
        actionType=action_type,
        patchScope=patch_scope,
        repairOwner="healer",
        strategySummary=_strategy_summary(
            failure_type=healing_input.failure.type,
            failure_stage=healing_input.failure.stage,
            action_type=action_type,
            patch_scope=patch_scope,
            changed_fields=changed_fields,
            helper_names=helper_names,
        ),
        changedFields=changed_fields,
        helperNames=helper_names,
        compatibility=compatibility,
    )
    episode_id = "repair-episode-" + stable_text_hash(
        "|".join(
            (
                healing_input.failure.fingerprint,
                after_hash,
                patch_scope,
                candidate.capability_id,
            )
        )
    )[:24]
    return RepairEpisodeExport(
        episodeId=episode_id,
        failureFingerprint=healing_input.failure.fingerprint,
        failureType=healing_input.failure.type,
        triageCategory=triage.category if triage else "unknown",
        normalizedCategory=(
            triage.normalized_category if triage else "TEST_IMPLEMENTATION_ERROR"
        ),
        failureStage=healing_input.failure.stage,
        semanticTargetSummary=_semantic_target_summary(healing_input),
        evidenceSummary=[
            f"failureType={healing_input.failure.type}",
            f"failureStage={healing_input.failure.stage}",
            f"activePageOriginHash={compatibility['siteOriginHash']}",
            f"candidateCount={len(healing_input.failure.candidates)}",
            "verification=Runner PASS after structured repair",
        ],
        repairOwner="healer",
        patchScope=patch_scope,
        patchSummary=patch_summary,
        beforeCodeHash=before_hash,
        afterCodeHash=after_hash,
        verificationStatus="PASSED",
        immutableIntentPreserved=True,
        compatibility=compatibility,
        provenance={
            "source": "runner_verified_harness_repair",
            "jobRef": _opaque_ref(job_id),
            "caseRef": _opaque_ref(case_id),
        },
        capabilityCandidate=candidate,
        createdAt=datetime.now().isoformat(timespec="seconds"),
    )
