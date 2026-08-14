"""Per-run artifact storage for local test executions."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .safety import redact_sensitive_data, redact_sensitive_text
from .paths import PROJECT_ROOT, RUNTIME_ROOT


RUNS_DIR = RUNTIME_ROOT / "runs"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
ACTIVE_PAGE_EVIDENCE_NAMES = {"active-page-context.json", "active-page-snapshot.txt"}
EVIDENCE_SUFFIXES = IMAGE_SUFFIXES | {
    ".zip",
    ".trace",
    ".har",
    ".webm",
    ".mp4",
    ".json",
    ".txt",
    ".md",
    ".log",
}
PATH_PATTERN = re.compile(
    r"(?P<path>(?:[A-Za-z]:[\\/][^\"'\s<>|]+|\.{0,2}[\\/][^\"'\s<>|]+|[\w.-]+[\\/][^\"'\s<>|]+|[\w.-]+)"
    r"\.(?:png|jpg|jpeg|webp|zip|trace|har|webm|mp4|json|txt|md|log))",
    flags=re.I,
)

STRUCTURED_EVIDENCE_KEYS = (
    "screenshots",
    "trace_paths",
    "tracePaths",
    "videos",
    "error_context_paths",
    "errorContextPaths",
    "page_snapshot_paths",
    "pageSnapshotPaths",
)


@dataclass(frozen=True)
class RunArtifact:
    run_id: str
    run_dir: Path
    metadata_path: Path
    result_path: Path
    steps_path: Path
    report_path: Path
    evidence_path: Path
    screenshots_dir: Path


def save_run_artifact(
    *,
    stage: str,
    result: BaseModel | dict[str, Any],
    initial_url: str,
    instruction: str,
    llm_provider: str,
    llm_model: str,
    case_id: str = "",
    source_case_id: str = "",
    plan_markdown: str = "",
    generated_code: str = "",
    failure_context: str = "",
    extra: dict[str, Any] | None = None,
) -> RunArtifact:
    run_id = _new_run_id(stage=stage, case_id=case_id)
    run_dir = RUNS_DIR / run_id
    screenshots_dir = run_dir / "screenshots"
    run_dir.mkdir(parents=True, exist_ok=True)
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    result_data = _model_to_dict(result)
    steps = [str(step) for step in result_data.get("steps", []) if str(step).strip()]
    copied_evidence, path_map = _store_evidence_files(
        [*steps, *_structured_evidence_path_hints(result_data)],
        screenshots_dir,
    )
    swept_evidence = _sweep_root_image_files(screenshots_dir, known_targets={item["stored_as"] for item in copied_evidence})
    copied_evidence.extend(swept_evidence)
    if path_map:
        steps = [_replace_paths(step, path_map) for step in steps]
        result_data["steps"] = steps
        _replace_result_path_fields(result_data, path_map)

    report_markdown = str(result_data.get("report_markdown") or "").strip()
    if report_markdown:
        if path_map:
            report_markdown = _replace_paths(report_markdown, path_map)
        report_markdown = _make_report_paths_relative(report_markdown, run_dir)
        result_data["report_markdown"] = report_markdown
        result_data["report_path"] = str(run_dir / "report.md")
        _make_result_report_paths_relative(result_data, run_dir)

    metadata = {
        "run_id": run_id,
        "stage": stage,
        "case_id": case_id,
        "source_case_id": source_case_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "target_url": initial_url,
        "instruction": redact_sensitive_text(instruction),
        "llm_provider": llm_provider,
        "llm_model": llm_model,
        "success": result_data.get("success"),
    }
    if extra:
        metadata["extra"] = redact_sensitive_data(extra)

    if stage == "runner" and not report_markdown:
        report_markdown = _fallback_runner_report(metadata, result_data)
        result_data["report_markdown"] = report_markdown
        result_data["report_path"] = str(run_dir / "report.md")

    _write_json(run_dir / "metadata.json", metadata)
    _write_json(run_dir / "result.json", redact_sensitive_data(result_data))
    (run_dir / "steps.md").write_text(_steps_markdown(steps), encoding="utf-8")
    if report_markdown:
        (run_dir / "report.md").write_text(redact_sensitive_text(report_markdown).strip() + "\n", encoding="utf-8")
    (run_dir / "plan.md").write_text(redact_sensitive_text(plan_markdown).strip() + "\n", encoding="utf-8")
    if generated_code.strip():
        (run_dir / "test.spec.ts").write_text(_redact_generated_code(generated_code).strip() + "\n", encoding="utf-8")
    if failure_context.strip():
        (run_dir / "failure_context.md").write_text(
            redact_sensitive_text(failure_context).strip() + "\n",
            encoding="utf-8",
        )

    _write_json(
        run_dir / "evidence.json",
        {
            "copied_files": copied_evidence,
            "screenshots_dir": str(screenshots_dir),
        },
    )

    return RunArtifact(
        run_id=run_id,
        run_dir=run_dir,
        metadata_path=run_dir / "metadata.json",
        result_path=run_dir / "result.json",
        steps_path=run_dir / "steps.md",
        report_path=run_dir / "report.md",
        evidence_path=run_dir / "evidence.json",
        screenshots_dir=screenshots_dir,
    )


def _new_run_id(*, stage: str, case_id: str = "") -> str:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    safe_stage = re.sub(r"[^a-zA-Z0-9_-]+", "-", stage.strip().lower()).strip("-") or "run"
    safe_case = re.sub(r"[^a-zA-Z0-9_-]+", "-", case_id.strip()).strip("-")
    return "-".join(part for part in (timestamp, safe_case, safe_stage) if part)


def _model_to_dict(result: BaseModel | dict[str, Any]) -> dict[str, Any]:
    if isinstance(result, dict):
        return dict(result)
    return result.model_dump()


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def _redact_generated_code(code: str) -> str:
    """Redact obvious literal credentials without corrupting TypeScript syntax."""

    redacted = str(code)
    redacted = re.sub(
        r"\busername\s*:\s*(['\"])(?P<value>(?!process\.env\.)[^'\"]+)\1",
        "username: process.env.TEST_USERNAME || ''",
        redacted,
        flags=re.I,
    )
    redacted = re.sub(
        r"\bpassword\s*:\s*(['\"])(?P<value>(?!process\.env\.)[^'\"]+)\1",
        "password: process.env.TEST_PASSWORD || ''",
        redacted,
        flags=re.I,
    )
    redacted = re.sub(
        r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![A-Z0-9.-])",
        "<redacted-email>",
        redacted,
        flags=re.I,
    )
    return redacted


def _steps_markdown(steps: list[str]) -> str:
    if not steps:
        return "# Steps\n\nNo step logs were recorded.\n"
    lines = ["# Steps", ""]
    lines.extend(f"{index}. {redact_sensitive_text(step)}" for index, step in enumerate(steps, start=1))
    lines.append("")
    return "\n".join(lines)


def _fallback_runner_report(metadata: dict[str, Any], result_data: dict[str, Any]) -> str:
    success = bool(result_data.get("success"))
    conclusion = "测试通过" if success else "测试未通过"
    summary = str(result_data.get("summary") or result_data.get("error") or "Runner 未提供摘要。")
    lines = [
        "# Runner 测试执行报告",
        "",
        "## 一、执行结论",
        f"- 结论：{conclusion}",
        f"- 摘要：{redact_sensitive_text(summary)}",
        f"- 退出码：{result_data.get('exit_code') if result_data.get('exit_code') is not None else '未产生'}",
        "",
        "## 二、测试目标",
        f"- 用例 ID：{metadata.get('case_id') or '未指定'}",
        f"- 目标地址：{metadata.get('target_url') or '未记录'}",
        f"- 用户需求：{metadata.get('instruction') or '未记录'}",
        "",
        "## 三、结果分析",
        "Runner 未生成详细报告正文，已根据本次执行结果生成最小报告。",
    ]
    return "\n".join(lines).strip() + "\n"


def _store_evidence_files(steps: list[str], screenshots_dir: Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    copied: list[dict[str, str]] = []
    path_map: dict[str, str] = {}
    for source in _candidate_evidence_paths(steps):
        if not _is_workspace_file(source):
            continue
        target_dir = screenshots_dir if source.suffix.lower() in IMAGE_SUFFIXES else screenshots_dir.parent
        target = _unique_target(target_dir / source.name)
        if _should_move_evidence(source):
            shutil.move(str(source), str(target))
            action = "moved"
        else:
            shutil.copy2(source, target)
            action = "copied"
        copied.append({"source": str(source), "stored_as": str(target), "action": action})
        path_map[str(source)] = str(target)
        try:
            path_map[str(source.relative_to(PROJECT_ROOT))] = str(target)
        except ValueError:
            pass
    return copied, path_map


def _replace_paths(text: str, path_map: dict[str, str]) -> str:
    updated = text
    for source, target in sorted(path_map.items(), key=lambda item: len(item[0]), reverse=True):
        updated = updated.replace(source, target)
        updated = updated.replace(source.replace("\\", "/"), target)
    return updated


def _replace_result_path_fields(result_data: dict[str, Any], path_map: dict[str, str]) -> None:
    for key in STRUCTURED_EVIDENCE_KEYS:
        values = result_data.get(key)
        if not isinstance(values, list):
            continue
        result_data[key] = [_replace_paths(str(value), path_map) for value in values]
    for key in ("active_page_contexts", "failure_diagnostics"):
        values = result_data.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            for path_key in ("context_path", "screenshot_path", "page_snapshot_path"):
                if value.get(path_key):
                    value[path_key] = _replace_paths(str(value[path_key]), path_map)
    report = result_data.get("report")
    if isinstance(report, dict):
        evidence = report.get("evidence")
        if isinstance(evidence, dict):
            for key in STRUCTURED_EVIDENCE_KEYS:
                values = evidence.get(key)
                if isinstance(values, list):
                    evidence[key] = [_replace_paths(str(value), path_map) for value in values]


def _make_report_paths_relative(report_markdown: str, run_dir: Path) -> str:
    updated = report_markdown
    for path in sorted(run_dir.rglob("*"), key=lambda item: len(str(item)), reverse=True):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(run_dir).as_posix()
        except ValueError:
            continue
        absolute = str(path)
        updated = updated.replace(absolute, relative)
        updated = updated.replace(absolute.replace("\\", "/"), relative)
    return updated


def _make_result_report_paths_relative(result_data: dict[str, Any], run_dir: Path) -> None:
    keys = STRUCTURED_EVIDENCE_KEYS

    def relative_values(values: object) -> list[str] | None:
        if not isinstance(values, list):
            return None
        result: list[str] = []
        for value in values:
            path = Path(str(value))
            try:
                result.append(path.relative_to(run_dir).as_posix())
            except ValueError:
                result.append(str(value).replace("\\", "/"))
        return result

    for key in keys:
        values = result_data.get(key)
        relative = relative_values(values)
        if relative is not None:
            result_data[key] = relative

    report = result_data.get("report")
    if not isinstance(report, dict):
        return
    evidence = report.get("evidence")
    if not isinstance(evidence, dict):
        return
    for key in keys:
        values = evidence.get(key)
        relative = relative_values(values)
        if relative is not None:
            evidence[key] = relative


def _structured_evidence_path_hints(result_data: dict[str, Any]) -> list[str]:
    """Return evidence paths that may not be repeated in human-readable steps."""

    hints: list[str] = []

    def add_values(value: object) -> None:
        if isinstance(value, str) and value.strip():
            hints.append(value)
        elif isinstance(value, list):
            for item in value:
                add_values(item)

    for key in STRUCTURED_EVIDENCE_KEYS:
        add_values(result_data.get(key))

    report = result_data.get("report")
    if isinstance(report, dict):
        evidence = report.get("evidence")
        if isinstance(evidence, dict):
            for key in STRUCTURED_EVIDENCE_KEYS:
                add_values(evidence.get(key))

    for collection_key, path_keys in (
        (
            "active_page_contexts",
            ("context_path", "screenshot_path", "page_snapshot_path"),
        ),
        (
            "failure_diagnostics",
            ("screenshot_path", "page_snapshot_path"),
        ),
    ):
        values = result_data.get(collection_key)
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            for key in path_keys:
                add_values(value.get(key))

    return hints


def _candidate_evidence_paths(steps: list[str]) -> list[Path]:
    seen: set[Path] = set()
    candidates: list[Path] = []
    for step in steps:
        for match in PATH_PATTERN.finditer(step):
            raw_path = match.group("path").strip()
            path = Path(raw_path)
            if not path.is_absolute():
                path = PROJECT_ROOT / path
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved.suffix.lower() not in EVIDENCE_SUFFIXES:
                continue
            if resolved.suffix.lower() in {".json", ".txt"} and resolved.name not in ACTIVE_PAGE_EVIDENCE_NAMES:
                continue
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            candidates.append(resolved)
    return candidates


def _is_workspace_file(path: Path) -> bool:
    resolved = path.resolve()
    if not any(
        _is_relative_to(resolved, root.resolve())
        for root in (PROJECT_ROOT, RUNTIME_ROOT)
    ):
        return False
    return path.is_file()


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _should_move_evidence(path: Path) -> bool:
    resolved = path.resolve()
    if resolved.suffix.lower() not in IMAGE_SUFFIXES:
        return False
    try:
        resolved.relative_to(RUNS_DIR.resolve())
        return False
    except ValueError:
        pass
    try:
        resolved.relative_to(PROJECT_ROOT)
    except ValueError:
        return False
    return True


def _sweep_root_image_files(screenshots_dir: Path, *, known_targets: set[str]) -> list[dict[str, str]]:
    swept: list[dict[str, str]] = []
    for source in PROJECT_ROOT.iterdir():
        if not source.is_file() or source.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        target = _unique_target(screenshots_dir / source.name)
        if str(target) in known_targets:
            continue
        shutil.move(str(source), str(target))
        swept.append({"source": str(source), "stored_as": str(target), "action": "moved-root-sweep"})
    return swept


def _unique_target(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    for index in range(1, 1000):
        candidate = path.with_name(f"{stem}-{index}{suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find a unique evidence filename for {path}.")
