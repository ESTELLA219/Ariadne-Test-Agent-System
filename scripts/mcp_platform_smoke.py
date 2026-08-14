"""External-platform simulator for the local Agent MCP server.

The script starts ``python -m agent.mcp_server`` over stdio and calls MCP tools
through the same contract used by the external test platform. It supports a quick smoke path plus
stage-specific commands for Architect, Planner, Generator, Runner, Healer, and
report inspection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DONE_STATUSES = {"completed", "failed"}


def _python_executable() -> str:
    venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file() and venv_python.stat().st_size > 0:
        return str(venv_python)
    return sys.executable


def _new_case_id(prefix: str = "external_platform_case") -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S')}"


def _read_text(*, text: str = "", path: str = "", default: str = "") -> str:
    if text:
        return text
    if path:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    return default


def _tool_payload(result: Any) -> Any:
    """Convert MCP CallToolResult content into normal Python data."""

    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured

    content = getattr(result, "content", None) or []
    if not content:
        return {}

    first = content[0]
    text = getattr(first, "text", None)
    if text is None:
        return [getattr(item, "model_dump", lambda: str(item))() for item in content]

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _print_json(title: str, payload: Any, *, quiet: bool = False) -> None:
    if quiet:
        return
    print(f"\n== {title} ==")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


class DemoRun:
    def __init__(self, *, quiet: bool = False) -> None:
        self.quiet = quiet
        self.records: list[dict[str, Any]] = []
        self.test_failures: list[str] = []

    async def call(self, session: ClientSession, tool_name: str, arguments: dict[str, Any]) -> Any:
        result = await session.call_tool(tool_name, arguments)
        payload = _tool_payload(result)
        self.record(tool_name, payload)
        return payload

    def record(self, title: str, payload: Any) -> None:
        self.records.append({"title": title, "payload": payload})
        _print_json(title, payload, quiet=self.quiet)

    def require_test_pass(self, status: dict[str, Any], *, command: str) -> None:
        error = _job_test_pass_error(status, command=command)
        if not error:
            return
        self.test_failures.append(error)
        self.record(f"{command} test result", {"success": False, "error": error})

    async def poll_job(
        self,
        session: ClientSession,
        job_id: str,
        *,
        timeout_seconds: float = 600.0,
        interval_seconds: float = 2.0,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            status = await self.call(session, "get_job_status", {"job_id": job_id})
            if not isinstance(status, dict):
                raise RuntimeError(f"get_job_status returned non-object payload: {status!r}")
            if status.get("status") in DONE_STATUSES:
                return status
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"Job {job_id} did not finish within {timeout_seconds:.0f}s.")
            await asyncio.sleep(interval_seconds)


def _write_output(path: str, payload: Any) -> None:
    if not path:
        return
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def _job_test_pass_error(status: dict[str, Any], *, command: str) -> str:
    job_status = str(status.get("status") or "")
    result = status.get("result") if isinstance(status.get("result"), dict) else {}
    if job_status != "completed":
        return f"{command} job ended with status {job_status or 'unknown'} instead of completed."
    if result.get("success") is not True:
        summary = str(result.get("summary") or result.get("failure_reason") or status.get("error") or "")
        return f"{command} job completed, but the test task did not pass: {summary or 'result.success is not true'}"
    return ""


def _job_id(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise RuntimeError(f"Expected job start payload object, got: {payload!r}")
    job_id = str(payload.get("job_id") or "")
    if not job_id:
        raise RuntimeError(f"Tool did not return job_id: {payload!r}")
    return job_id


def _case_id(args: argparse.Namespace, prefix: str = "external_platform_case") -> str:
    return args.case_id or _new_case_id(prefix)


def _common_ids(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "platform_project_id": getattr(args, "platform_project_id", "") or "",
        "platform_suite_id": getattr(args, "platform_suite_id", "") or "",
        "platform_case_id": getattr(args, "platform_case_id", "") or "",
    }


def _suite_item_refs(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "suite_id": getattr(args, "suite_id", "") or "",
        "suite_item_id": getattr(args, "suite_item_id", "") or "",
    }


def _provider_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "llm_provider": getattr(args, "llm_provider", None),
        "llm_model": getattr(args, "llm_model", None),
    }


def _headless_arg(args: argparse.Namespace) -> bool | None:
    return getattr(args, "browser_headless", None)


async def _load_case_state_if_needed(
    run: DemoRun,
    session: ClientSession,
    *,
    case_id: str,
    enabled: bool,
) -> dict[str, Any]:
    if not enabled or not case_id:
        return {}
    payload = await run.call(session, "get_case_state", {"case_id": case_id})
    return payload if isinstance(payload, dict) else {}


async def cmd_tools(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    tools = await session.list_tools()
    run.record("available tools", [tool.name for tool in tools.tools])


async def cmd_smoke(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_smoke_case")
    await cmd_tools(run, session, args)
    await run.call(
        session,
        "save_plan",
        {
            "case_id": case_id,
            "initial_url": args.initial_url,
            "instruction": args.instruction,
            "plan_markdown": "# Smoke Plan\n\n1. Save this platform-edited plan through MCP.\n2. Read it back from case state.",
            "platform_project_id": "demo_project",
            "platform_suite_id": "demo_suite",
            "platform_case_id": "demo_case",
        },
    )
    await run.call(session, "get_case_state", {"case_id": case_id})
    await run.call(
        session,
        "match_route_assets",
        {"initial_url": args.initial_url, "instruction": args.instruction, "limit": 3},
    )
    await run.call(
        session,
        "resolve_route_asset_artifacts",
        {
            "case_id": case_id,
            "initial_url": args.initial_url,
            "instruction": args.instruction,
            "match_limit": 1,
        },
    )
    if args.skip_runner_job:
        return

    job = await run.call(
        session,
        "start_case_run",
        {
            "case_id": case_id,
            "initial_url": args.initial_url,
            "instruction": args.instruction,
            "generated_code": "",
            "plan_markdown": "# Smoke Plan\n\nRunner is expected to reject empty generated code.",
            "save_passed_case": False,
        },
    )
    await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    await run.call(session, "get_case_state", {"case_id": case_id})


async def cmd_save_plan(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args)
    await run.call(
        session,
        "save_plan",
        {
            "case_id": case_id,
            "initial_url": args.initial_url,
            "instruction": args.instruction,
            "plan_markdown": _read_text(text=args.plan_text, path=args.plan_file),
            **_common_ids(args),
        },
    )


async def cmd_case_state(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    await run.call(session, "get_case_state", {"case_id": args.case_id})


async def cmd_match_assets(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    await run.call(
        session,
        "match_route_assets",
        {"initial_url": args.initial_url, "instruction": args.instruction, "limit": args.limit},
    )


async def cmd_resolve_assets(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    await run.call(
        session,
        "resolve_route_asset_artifacts",
        {
            "instruction": args.instruction,
            "initial_url": args.initial_url,
            "route_asset_ids": args.route_asset_ids,
            "include_generated_code": not args.no_generated_code,
            "persist_to_case_state": not args.no_persist,
            "mark_used": not args.no_mark_used,
            "match_limit": args.limit,
            **_suite_item_refs(args),
            **{**_common_ids(args), "case_id": args.case_id},
        },
    )


async def cmd_architect(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_architect_case")
    job = await run.call(
        session,
        "run_architect",
        {
            "instruction": args.instruction,
            "initial_url": args.initial_url,
            "max_drafts": args.max_drafts,
            "max_permission_mode": args.max_permission_mode,
            **_provider_args(args),
            **{**_common_ids(args), "case_id": case_id},
        },
    )
    await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    await run.call(session, "get_case_state", {"case_id": case_id})


async def cmd_planner(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_planner_case")
    job = await run.call(
        session,
        "run_planner",
        {
            "instruction": args.instruction,
            "initial_url": args.initial_url,
            "existing_plan": _read_text(text=args.existing_plan_text, path=args.existing_plan_file),
            "revision_feedback": args.revision_feedback,
            "browser_headless": _headless_arg(args),
            "explorer_enabled": not args.no_explorer,
            "prepared_case_context": _read_text(text=args.prepared_context_text, path=args.prepared_context_file),
            "setup_action_dsl": _read_text(text=args.setup_action_dsl_text, path=args.setup_action_dsl_file),
            "max_permission_mode": args.max_permission_mode,
            "allow_security_challenges": args.allow_security_challenges,
            **_provider_args(args),
            **_suite_item_refs(args),
            **{**_common_ids(args), "case_id": case_id},
        },
    )
    await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    await run.call(session, "get_case_state", {"case_id": case_id})


async def cmd_generator(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_generator_case")
    state = await _load_case_state_if_needed(run, session, case_id=case_id, enabled=args.from_case)
    instruction = args.instruction or str(state.get("requirement") or "")
    initial_url = args.initial_url if args.initial_url is not None else state.get("initial_url")
    approved_plan = _read_text(
        text=args.approved_plan_text,
        path=args.approved_plan_file,
        default=str(state.get("plan_markdown") or ""),
    )
    job = await run.call(
        session,
        "run_generator",
        {
            "instruction": instruction,
            "initial_url": initial_url,
            "approved_plan": approved_plan,
            "verify_with_runner": args.verify_with_runner,
            "browser_headless": _headless_arg(args),
            "setup_action_dsl": _read_text(text=args.setup_action_dsl_text, path=args.setup_action_dsl_file),
            "setup_context": _read_text(text=args.setup_context_text, path=args.setup_context_file),
            **_provider_args(args),
            **_suite_item_refs(args),
            **{**_common_ids(args), "case_id": case_id},
        },
    )
    await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    await run.call(session, "get_case_state", {"case_id": case_id})


async def cmd_save_generated_code(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args)
    await run.call(
        session,
        "save_generated_code",
        {
            "case_id": case_id,
            "initial_url": args.initial_url,
            "instruction": args.instruction,
            "generated_code": _read_text(text=args.generated_code_text, path=args.generated_code_file),
            "action_dsl": _read_text(text=args.action_dsl_text, path=args.action_dsl_file),
            **_common_ids(args),
        },
    )


async def cmd_runner(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_runner_case")
    state = await _load_case_state_if_needed(run, session, case_id=case_id, enabled=args.from_case)
    instruction = args.instruction or str(state.get("requirement") or "")
    initial_url = args.initial_url if args.initial_url is not None else state.get("initial_url")
    generated_code = _read_text(
        text=args.generated_code_text,
        path=args.generated_code_file,
        default=str(state.get("generated_code") or ""),
    )
    plan_markdown = _read_text(text=args.plan_text, path=args.plan_file, default=str(state.get("plan_markdown") or ""))
    action_dsl = _read_text(text=args.action_dsl_text, path=args.action_dsl_file, default=str(state.get("action_dsl") or ""))
    job = await run.call(
        session,
        "start_case_run",
        {
            "case_id": case_id,
            "initial_url": initial_url,
            "instruction": instruction,
            "generated_code": generated_code,
            "plan_markdown": plan_markdown,
            "action_dsl": action_dsl,
            "browser_headless": _headless_arg(args),
            "save_passed_case": args.save_passed_case,
            **_common_ids(args),
        },
    )
    final_status = await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    run.require_test_pass(final_status, command="runner")
    await run.call(session, "get_case_state", {"case_id": case_id})
    if args.fetch_report:
        await run.call(session, "get_run_report", {"job_id": final_status.get("job_id", "")})


async def cmd_healer(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_healer_case")
    state = await _load_case_state_if_needed(run, session, case_id=case_id, enabled=args.from_case)
    instruction = args.instruction or str(state.get("requirement") or "")
    initial_url = args.initial_url if args.initial_url is not None else state.get("initial_url")
    job = await run.call(
        session,
        "run_healer",
        {
            "case_id": case_id,
            "initial_url": initial_url,
            "instruction": instruction,
            "approved_plan": _read_text(
                text=args.approved_plan_text,
                path=args.approved_plan_file,
                default=str(state.get("plan_markdown") or ""),
            ),
            "action_dsl": _read_text(text=args.action_dsl_text, path=args.action_dsl_file, default=str(state.get("action_dsl") or "")),
            "generated_code": _read_text(
                text=args.generated_code_text,
                path=args.generated_code_file,
                default=str(state.get("generated_code") or ""),
            ),
            "failure_context": _read_text(
                text=args.failure_context_text,
                path=args.failure_context_file,
                default=str(state.get("failure_context") or ""),
            ),
            **_provider_args(args),
            **_common_ids(args),
        },
    )
    await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    await run.call(session, "get_case_state", {"case_id": case_id})


async def cmd_full_run(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    case_id = _case_id(args, "external_platform_full_case")
    job = await run.call(
        session,
        "start_full_agent_run",
        {
            "case_id": case_id,
            "instruction": args.instruction,
            "initial_url": args.initial_url,
            "max_drafts": args.max_drafts,
            "browser_headless": _headless_arg(args),
            "planner_explorer_enabled": not args.no_planner_explorer,
            "generator_live_verify": args.generator_live_verify,
            "auto_heal": not args.no_auto_heal,
            "route_asset_match_limit": args.route_asset_match_limit,
            "direct_reuse_min_score": args.direct_reuse_min_score,
            "max_auto_items": args.max_auto_items,
            "stop_on_failure": not args.no_stop_on_failure,
            "suite_pipeline_mode": not args.no_suite_pipeline,
            "max_permission_mode": args.max_permission_mode,
            "allow_security_challenges": args.allow_security_challenges,
            **_provider_args(args),
            **_common_ids(args),
        },
    )
    final_status = await run.poll_job(session, _job_id(job), timeout_seconds=args.timeout, interval_seconds=args.interval)
    run.require_test_pass(final_status, command="full-run")
    await run.call(session, "get_case_state", {"case_id": str(final_status.get("case_id") or case_id)})
    if args.fetch_report:
        await run.call(session, "get_run_report", {"job_id": final_status.get("job_id", "")})


async def cmd_report(run: DemoRun, session: ClientSession, args: argparse.Namespace) -> None:
    await run.call(session, "get_run_report", {"job_id": args.job_id, "run_id": args.run_id, "case_id": args.case_id})


def _add_stage_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--case-id", default="")
    parser.add_argument("--suite-id", default="", help="Internal Agent suite_id returned by Architect.")
    parser.add_argument("--suite-item-id", default="", help="Internal draft_id or route_id inside an Agent suite.")
    parser.add_argument("--platform-project-id", default="")
    parser.add_argument("--platform-suite-id", default="")
    parser.add_argument("--platform-case-id", default="")
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--interval", type=float, default=2.0)


def _add_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--llm-provider", default=None)
    parser.add_argument("--llm-model", default=None)


def _add_headless_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--headless", dest="browser_headless", action="store_true")
    group.add_argument("--headed", dest="browser_headless", action="store_false")
    parser.set_defaults(browser_headless=None)


def _add_permission_args(parser: argparse.ArgumentParser) -> None:
    max_group = parser.add_mutually_exclusive_group()
    max_group.add_argument("--max-permission-mode", dest="max_permission_mode", action="store_true")
    max_group.add_argument("--no-max-permission-mode", dest="max_permission_mode", action="store_false")
    parser.set_defaults(max_permission_mode=None)
    security_group = parser.add_mutually_exclusive_group()
    security_group.add_argument("--allow-security-challenges", dest="allow_security_challenges", action="store_true")
    security_group.add_argument("--no-security-challenges", dest="allow_security_challenges", action="store_false")
    parser.set_defaults(allow_security_challenges=None)


def _add_smoke_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--case-id", default="")
    parser.add_argument("--initial-url", default="https://example.test")
    parser.add_argument("--instruction", default="External platform smoke: verify Agent MCP tool calls.")
    parser.add_argument("--skip-runner-job", action="store_true")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--interval", type=float, default=0.5)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Call local Agent MCP tools like an external test platform.")
    parser.add_argument("--verbose", action="store_true", help="Show MCP server stderr logs.")
    parser.add_argument("--quiet", action="store_true", help="Do not print JSON payloads to stdout.")
    parser.add_argument("--output", default="", help="Write all call payloads to this JSON file.")
    _add_smoke_args(parser)

    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("tools", help="List MCP tools.")

    smoke = subparsers.add_parser("smoke", help="Run the default no-LLM MCP smoke test.")
    _add_smoke_args(smoke)

    save_plan = subparsers.add_parser("save-plan", help="Persist a platform-edited plan.")
    _add_stage_common(save_plan)
    save_plan.add_argument("--initial-url", default=None)
    save_plan.add_argument("--instruction", default="")
    save_plan.add_argument("--plan-text", default="")
    save_plan.add_argument("--plan-file", default="")

    case_state = subparsers.add_parser("case-state", help="Read persisted case state.")
    case_state.add_argument("--case-id", required=True)

    match_assets = subparsers.add_parser("match-assets", help="Match route assets for a requirement.")
    match_assets.add_argument("--initial-url", default=None)
    match_assets.add_argument("--instruction", required=True)
    match_assets.add_argument("--limit", type=int, default=5)

    resolve_assets = subparsers.add_parser("resolve-assets", help="Resolve route asset plan/DSL/code for an external platform.")
    _add_stage_common(resolve_assets)
    resolve_assets.add_argument("--initial-url", default=None)
    resolve_assets.add_argument("--instruction", default="")
    resolve_assets.add_argument("--route-asset-ids", nargs="*", default=[])
    resolve_assets.add_argument("--limit", type=int, default=1)
    resolve_assets.add_argument("--no-generated-code", action="store_true")
    resolve_assets.add_argument("--no-persist", action="store_true")
    resolve_assets.add_argument("--no-mark-used", action="store_true")

    architect = subparsers.add_parser("architect", help="Start Architect and poll its job.")
    _add_stage_common(architect)
    _add_model_args(architect)
    _add_permission_args(architect)
    architect.add_argument("--initial-url", default=None)
    architect.add_argument("--instruction", required=True)
    architect.add_argument("--max-drafts", type=int, default=None)

    planner = subparsers.add_parser("planner", help="Start Planner and poll its job.")
    _add_stage_common(planner)
    _add_model_args(planner)
    _add_headless_args(planner)
    _add_permission_args(planner)
    planner.add_argument("--initial-url", default=None)
    planner.add_argument("--instruction", required=True)
    planner.add_argument("--existing-plan-text", default="")
    planner.add_argument("--existing-plan-file", default="")
    planner.add_argument("--revision-feedback", default="")
    planner.add_argument("--prepared-context-text", default="")
    planner.add_argument("--prepared-context-file", default="")
    planner.add_argument("--setup-action-dsl-text", default="")
    planner.add_argument("--setup-action-dsl-file", default="")
    planner.add_argument("--no-explorer", action="store_true")

    generator = subparsers.add_parser("generator", help="Start Generator and poll its job.")
    _add_stage_common(generator)
    _add_model_args(generator)
    _add_headless_args(generator)
    generator.add_argument("--from-case", action="store_true", help="Load missing instruction/plan from case state.")
    generator.add_argument("--initial-url", default=None)
    generator.add_argument("--instruction", default="")
    generator.add_argument("--approved-plan-text", default="")
    generator.add_argument("--approved-plan-file", default="")
    generator.add_argument("--verify-with-runner", action="store_true")
    generator.add_argument("--setup-action-dsl-text", default="")
    generator.add_argument("--setup-action-dsl-file", default="")
    generator.add_argument("--setup-context-text", default="")
    generator.add_argument("--setup-context-file", default="")

    save_code = subparsers.add_parser("save-code", help="Persist platform-edited generated code.")
    _add_stage_common(save_code)
    save_code.add_argument("--initial-url", default=None)
    save_code.add_argument("--instruction", default="")
    save_code.add_argument("--generated-code-text", default="")
    save_code.add_argument("--generated-code-file", default="")
    save_code.add_argument("--action-dsl-text", default="")
    save_code.add_argument("--action-dsl-file", default="")

    runner = subparsers.add_parser("runner", help="Start Runner and poll its job.")
    _add_stage_common(runner)
    _add_headless_args(runner)
    runner.add_argument("--from-case", action="store_true", help="Load missing instruction/code/plan from case state.")
    runner.add_argument("--initial-url", default=None)
    runner.add_argument("--instruction", default="")
    runner.add_argument("--generated-code-text", default="")
    runner.add_argument("--generated-code-file", default="")
    runner.add_argument("--plan-text", default="")
    runner.add_argument("--plan-file", default="")
    runner.add_argument("--action-dsl-text", default="")
    runner.add_argument("--action-dsl-file", default="")
    runner.add_argument("--fetch-report", action="store_true")
    save_group = runner.add_mutually_exclusive_group()
    save_group.add_argument("--save-passed-case", dest="save_passed_case", action="store_true")
    save_group.add_argument("--no-save-passed-case", dest="save_passed_case", action="store_false")
    runner.set_defaults(save_passed_case=True)

    healer = subparsers.add_parser("healer", help="Start Healer and poll its job.")
    _add_stage_common(healer)
    _add_model_args(healer)
    healer.add_argument("--from-case", action="store_true", help="Load missing inputs from case state.")
    healer.add_argument("--initial-url", default=None)
    healer.add_argument("--instruction", default="")
    healer.add_argument("--approved-plan-text", default="")
    healer.add_argument("--approved-plan-file", default="")
    healer.add_argument("--action-dsl-text", default="")
    healer.add_argument("--action-dsl-file", default="")
    healer.add_argument("--generated-code-text", default="")
    healer.add_argument("--generated-code-file", default="")
    healer.add_argument("--failure-context-text", default="")
    healer.add_argument("--failure-context-file", default="")

    full_run = subparsers.add_parser("full-run", help="Start full Agent workflow and poll its job.")
    _add_stage_common(full_run)
    _add_model_args(full_run)
    _add_headless_args(full_run)
    _add_permission_args(full_run)
    full_run.add_argument("--initial-url", default=None)
    full_run.add_argument("--instruction", required=True)
    full_run.add_argument("--max-drafts", type=int, default=None)
    full_run.add_argument("--no-planner-explorer", action="store_true")
    full_run.add_argument("--generator-live-verify", action="store_true")
    full_run.add_argument("--no-auto-heal", action="store_true")
    full_run.add_argument("--route-asset-match-limit", type=int, default=5)
    full_run.add_argument("--direct-reuse-min-score", type=float, default=0.68)
    full_run.add_argument("--max-auto-items", type=int, default=10)
    full_run.add_argument("--no-stop-on-failure", action="store_true")
    full_run.add_argument("--no-suite-pipeline", action="store_true", help="Use the legacy per-item full-agent runner instead of one cumulative suite pipeline.")
    full_run.add_argument("--fetch-report", action="store_true")

    report = subparsers.add_parser("report", help="Read report by job_id, run_id, or case_id.")
    report.add_argument("--job-id", default="")
    report.add_argument("--run-id", default="")
    report.add_argument("--case-id", default="")

    return parser


def _normalize_global_argv(argv: list[str]) -> list[str]:
    """Allow global flags before or after a subcommand."""

    extracted: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in {"--quiet", "--verbose"}:
            extracted.append(item)
            index += 1
            continue
        if item == "--output":
            if index + 1 >= len(argv):
                rest.append(item)
                index += 1
                continue
            extracted.extend([item, argv[index + 1]])
            index += 2
            continue
        if item.startswith("--output="):
            extracted.append(item)
            index += 1
            continue
        rest.append(item)
        index += 1
    return [*extracted, *rest]


async def _run_with_session(args: argparse.Namespace) -> DemoRun:
    server = StdioServerParameters(
        command=_python_executable(),
        args=["-m", "agent.mcp_server"],
        cwd=str(PROJECT_ROOT),
    )
    run = DemoRun(quiet=args.quiet)
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        errlog = sys.stderr if args.verbose else devnull
        async with stdio_client(server, errlog=errlog) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                command = args.command or "smoke"
                handlers = {
                    "tools": cmd_tools,
                    "smoke": cmd_smoke,
                    "save-plan": cmd_save_plan,
                    "case-state": cmd_case_state,
                    "match-assets": cmd_match_assets,
                    "resolve-assets": cmd_resolve_assets,
                    "architect": cmd_architect,
                    "planner": cmd_planner,
                    "generator": cmd_generator,
                    "save-code": cmd_save_generated_code,
                    "runner": cmd_runner,
                    "healer": cmd_healer,
                    "full-run": cmd_full_run,
                    "report": cmd_report,
                }
                await handlers[command](run, session, args)
    return run


async def main() -> None:
    args = _build_parser().parse_args(_normalize_global_argv(sys.argv[1:]))
    run = await _run_with_session(args)
    _write_output(args.output, {"records": run.records, "test_failures": run.test_failures})
    if run.test_failures:
        raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
