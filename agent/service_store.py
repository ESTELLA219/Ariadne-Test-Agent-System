"""Local JSON store for the Agent service layer.

The external platform remains the owner of business data. This store only keeps
Agent execution state and artifact references that MCP clients can inspect.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .case_identity import case_id_for, normalize_instruction, normalize_url
from .paths import PROJECT_ROOT, RUNTIME_ROOT
from .safety import redact_sensitive_data, redact_sensitive_text
from .schemas import HarnessTimelineEvent
from .service_schemas import CaseState, JobState, ServiceEvent


AGENT_STATE_DIR = RUNTIME_ROOT / "agent_state"
CASE_STATE_DIR = AGENT_STATE_DIR / "cases"
JOB_STATE_DIR = AGENT_STATE_DIR / "jobs"
_WRITE_LOCKS_GUARD = threading.Lock()
_WRITE_LOCKS: dict[str, threading.Lock] = {}
_REPLACE_RETRY_DELAYS_SECONDS = (0.02, 0.05, 0.1, 0.2, 0.4, 0.8, 1.0)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.:-]+", "-", value.strip()).strip("-")
    return cleaned[:120]


def resolve_case_id(
    *,
    initial_url: str | None,
    instruction: str,
    case_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
) -> str:
    if case_id.strip():
        safe = _safe_segment(case_id)
        if not safe:
            raise ValueError("case_id contains no safe characters.")
        return safe

    if platform_case_id.strip() or platform_suite_id.strip() or platform_project_id.strip():
        digest = hashlib.sha256(
            json.dumps(
                {
                    "platform_project_id": platform_project_id.strip(),
                    "platform_suite_id": platform_suite_id.strip(),
                    "platform_case_id": platform_case_id.strip(),
                    "target_url": normalize_url(initial_url),
                    "instruction": normalize_instruction(instruction),
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return f"case_{digest[:16]}"

    if not instruction.strip():
        raise ValueError("instruction is required when case_id is not provided.")
    return case_id_for(initial_url, instruction)


def new_job_id(kind: str) -> str:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    safe_kind = _safe_segment(kind.lower()) or "job"
    return f"job_{timestamp}_{safe_kind}"


def event(stage: str, message: str, *, level: str = "info") -> ServiceEvent:
    safe_level = level if level in {"info", "warning", "error"} else "info"
    return ServiceEvent(at=now_iso(), stage=stage, message=message, level=safe_level)  # type: ignore[arg-type]


def harness_event(
    *,
    stage: str,
    event_type: str,
    run_id: str = "",
    case_id: str = "",
    attempt_number: int = 0,
    failure_fingerprint: str = "",
    triage_category: str = "",
    normalized_category: str = "UNKNOWN",
    recovery_owner: str = "",
    decision: str = "",
    reason: str = "",
    patch_scope: str = "NONE",
    before_code_hash: str = "",
    after_code_hash: str = "",
    artifact_references: dict[str, Any] | None = None,
    terminal_status: str = "",
    internal_only: bool = True,
) -> HarnessTimelineEvent:
    """Build one redacted typed event used by both CaseState and JobState."""

    return HarnessTimelineEvent.model_validate(
        {
            "timestamp": now_iso(),
            "runId": run_id,
            "caseId": case_id,
            "stage": stage,
            "eventType": event_type,
            "attemptNumber": max(0, int(attempt_number or 0)),
            "failureFingerprint": failure_fingerprint,
            "triageCategory": triage_category,
            "normalizedCategory": normalized_category or "UNKNOWN",
            "recoveryOwner": recovery_owner,
            "decision": redact_sensitive_text(decision),
            "reason": redact_sensitive_text(reason),
            "patchScope": patch_scope or "NONE",
            "beforeCodeHash": before_code_hash,
            "afterCodeHash": after_code_hash,
            "artifactReferences": redact_sensitive_data(artifact_references or {}),
            "terminalStatus": terminal_status,
            "internalOnly": bool(internal_only),
        }
    )


def case_state_path(case_id: str) -> Path:
    safe = _safe_segment(case_id)
    if not safe:
        raise ValueError("Invalid case_id.")
    return CASE_STATE_DIR / safe / "state.json"


def job_state_path(job_id: str) -> Path:
    safe = _safe_segment(job_id)
    if not safe:
        raise ValueError("Invalid job_id.")
    return JOB_STATE_DIR / f"{safe}.json"


def load_case_state(case_id: str) -> CaseState | None:
    path = case_state_path(case_id)
    if not path.is_file():
        return None
    try:
        return CaseState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_case_state(state: CaseState) -> CaseState:
    now = now_iso()
    payload = state.model_copy(
        update={
            "created_at": state.created_at or now,
            "updated_at": now,
        }
    )
    path = case_state_path(payload.case_id)
    _write_json(path, payload.model_dump())
    return payload


def load_job_state(job_id: str) -> JobState | None:
    path = job_state_path(job_id)
    if not path.is_file():
        return None
    try:
        return JobState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_job_state(state: JobState) -> JobState:
    now = now_iso()
    payload = state.model_copy(
        update={
            "created_at": state.created_at or now,
            "updated_at": now,
        }
    )
    path = job_state_path(payload.job_id)
    lock = _write_lock_for(path)
    with lock:
        if path.is_file():
            try:
                existing = JobState.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = None
            if existing is not None:
                existing_result = existing.result if isinstance(existing.result, dict) else {}
                incoming_result = payload.result if isinstance(payload.result, dict) else {}
                if (
                    existing_result.get("cancelled") is True
                    and incoming_result.get("cancelled") is not True
                ):
                    return existing
        _write_json(path, payload.model_dump())
        return payload


def recover_interrupted_jobs(
    *,
    message: str = "Agent service restarted before this job reached a terminal state.",
) -> list[str]:
    """Mark jobs orphaned by a previous Agent process as failed.

    Thread-pool work cannot survive a process restart, but the JSON job state
    intentionally does. Without this reconciliation, remote platform clients
    keep polling a permanently ``running`` job after the Agent is restarted.
    Call this once while constructing the production service, before accepting
    new work.
    """
    recovered: list[str] = []
    if not JOB_STATE_DIR.is_dir():
        return recovered

    for path in sorted(JOB_STATE_DIR.glob("*.json")):
        try:
            state = JobState.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if state.status not in {"queued", "running"}:
            continue

        failure = {
            "success": False,
            "cancelled": True,
            "interrupted_by_restart": True,
            "failed_stage": state.current_stage or state.kind,
            "failure_reason": message,
            "summary": message,
        }
        existing_result = state.result if isinstance(state.result, dict) else {}
        save_job_state(
            state.model_copy(
                update={
                    "status": "failed",
                    "progress": 1.0,
                    "error": message,
                    "result": {**existing_result, **failure},
                    "events": [
                        *state.events,
                        event("service_restart", message, level="error"),
                    ],
                    "completed_at": now_iso(),
                }
            )
        )
        recovered.append(state.job_id)

    return recovered


def append_case_event(case_id: str, item: ServiceEvent) -> CaseState | None:
    state = load_case_state(case_id)
    if not state:
        return None
    return save_case_state(state.model_copy(update={"events": [*state.events, item]}))


def append_job_event(job_id: str, item: ServiceEvent) -> JobState | None:
    state = load_job_state(job_id)
    if not state:
        return None
    return save_job_state(state.model_copy(update={"events": [*state.events, item]}))


def read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_lock_for(path: Path) -> threading.Lock:
    key = str(path.absolute())
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def _replace_with_retry(source: Path, target: Path) -> None:
    for attempt, delay in enumerate((*_REPLACE_RETRY_DELAYS_SECONDS, None)):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
    lock = _write_lock_for(path)
    with lock:
        temp_path = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with temp_path.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(temp_path, path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
