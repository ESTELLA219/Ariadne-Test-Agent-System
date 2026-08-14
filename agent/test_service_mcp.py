from __future__ import annotations

import asyncio

import sys
import subprocess
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import cases, run_artifacts, service as service_module, service_store
from agent.healing import build_immutable_expectation_manifest
from agent.service import AgentService, _manifest_requirement_candidate
from agent.schemas import GeneratedTestResult
from agent.service_schemas import (
    CaseState,
    GeneratorRequest,
    PlatformBatchCase,
    PlatformBatchRunRequest,
    SavePlanRequest,
)


def _assert_import_does_not_load_streamlit(*module_names: str) -> None:
    imports = "; ".join(f"import {name}" for name in module_names)
    script = f"{imports}; import sys; raise SystemExit(1 if 'streamlit' in sys.modules else 0)"
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "Agent/MCP import unexpectedly loaded Streamlit in a clean interpreter.\n"
            f"stdout: {completed.stdout}\nstderr: {completed.stderr}"
        )


class AgentServiceStateTests(unittest.TestCase):
    def test_platform_batch_does_not_start_duplicate_generator_runner_by_default(self) -> None:
        request = PlatformBatchRunRequest(
            cases=[PlatformBatchCase(platform_case_id="case-1")]
        )

        self.assertFalse(request.generator_live_verify)

    def test_platform_mcp_legacy_three_candidate_value_uses_success_first_default(self) -> None:
        from agent.mcp_server import start_platform_batch_auto

        captured: dict[str, object] = {}

        class FakeService:
            def start_platform_batch_run(self, request: object, *, owner_client_id: str = "") -> object:
                captured["request"] = request
                captured["owner_client_id"] = owner_client_id
                return {"job_id": "job-test"}

        with (
            patch("agent.mcp_server._authorized_platform_target_id", return_value="target-1"),
            patch("agent.mcp_server._authenticated_client_id", return_value="client-1"),
            patch("agent.mcp_server.get_default_service", return_value=FakeService()),
        ):
            start_platform_batch_auto(
                cases=[{"platform_case_id": "case-1"}],
                platform_target_id="target-1",
                auto_recovery_max_cycles=3,
            )

        request = captured["request"]
        self.assertEqual(50, getattr(request, "auto_recovery_max_cycles"))

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.original_agent_state_dir = service_store.AGENT_STATE_DIR
        self.original_case_state_dir = service_store.CASE_STATE_DIR
        self.original_job_state_dir = service_store.JOB_STATE_DIR
        self.original_runs_dir = run_artifacts.RUNS_DIR
        self.original_service_runs_dir = service_module.RUNS_DIR
        self.original_cases_dir = cases.CASES_DIR
        service_store.AGENT_STATE_DIR = root / "agent_state"
        service_store.CASE_STATE_DIR = service_store.AGENT_STATE_DIR / "cases"
        service_store.JOB_STATE_DIR = service_store.AGENT_STATE_DIR / "jobs"
        run_artifacts.RUNS_DIR = root / "runs"
        service_module.RUNS_DIR = run_artifacts.RUNS_DIR
        cases.CASES_DIR = root / "cases"

    def tearDown(self) -> None:
        service_store.AGENT_STATE_DIR = self.original_agent_state_dir
        service_store.CASE_STATE_DIR = self.original_case_state_dir
        service_store.JOB_STATE_DIR = self.original_job_state_dir
        run_artifacts.RUNS_DIR = self.original_runs_dir
        service_module.RUNS_DIR = self.original_service_runs_dir
        cases.CASES_DIR = self.original_cases_dir
        self.tempdir.cleanup()

    def test_save_plan_persists_case_state_without_streamlit(self) -> None:
        old_agent_state_dir = service_store.AGENT_STATE_DIR
        old_case_state_dir = service_store.CASE_STATE_DIR
        old_job_state_dir = service_store.JOB_STATE_DIR
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service_store.AGENT_STATE_DIR = root
            service_store.CASE_STATE_DIR = root / "cases"
            service_store.JOB_STATE_DIR = root / "jobs"
            try:
                service = AgentService(max_workers=1)
                saved = service.save_plan(
                    SavePlanRequest(
                        case_id="unit_service_case",
                        plan_markdown="# Plan\n\n- Check the state.",
                    )
                )
                loaded = service.get_case_state("unit_service_case")
            finally:
                service_store.AGENT_STATE_DIR = old_agent_state_dir
                service_store.CASE_STATE_DIR = old_case_state_dir
                service_store.JOB_STATE_DIR = old_job_state_dir

        self.assertEqual(saved.case_id, "unit_service_case")
        self.assertEqual(loaded.current_stage, "plan_saved")
        self.assertIn("Check the state", loaded.plan_markdown)
        _assert_import_does_not_load_streamlit("agent.service")

    def test_case_state_requirement_updates_when_reusing_case_id(self) -> None:
        old_agent_state_dir = service_store.AGENT_STATE_DIR
        old_case_state_dir = service_store.CASE_STATE_DIR
        old_job_state_dir = service_store.JOB_STATE_DIR
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service_store.AGENT_STATE_DIR = root
            service_store.CASE_STATE_DIR = root / "cases"
            service_store.JOB_STATE_DIR = root / "jobs"
            try:
                service = AgentService(max_workers=1)
                service._ensure_case_state(
                    case_id="reused_case",
                    instruction="old instruction",
                    initial_url="https://example.test",
                )
                updated = service._ensure_case_state(
                    case_id="reused_case",
                    instruction="new instruction",
                    initial_url="https://example.test",
                )
            finally:
                service_store.AGENT_STATE_DIR = old_agent_state_dir
                service_store.CASE_STATE_DIR = old_case_state_dir
                service_store.JOB_STATE_DIR = old_job_state_dir

        self.assertEqual("new instruction", updated.requirement)

    def test_frozen_manifest_keeps_business_requirement_outside_runtime_auth_wrapper(self) -> None:
        old_agent_state_dir = service_store.AGENT_STATE_DIR
        old_case_state_dir = service_store.CASE_STATE_DIR
        old_job_state_dir = service_store.JOB_STATE_DIR
        raw_requirement = "查看序号为 7 的办酒场所详情"
        wrapped_requirement = (
            "Platform runtime authentication contract:\n"
            "platform_auth_strategy=password_login\n\n"
            "Current route/case instruction:\n"
            f"{raw_requirement}"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service_store.AGENT_STATE_DIR = root
            service_store.CASE_STATE_DIR = root / "cases"
            service_store.JOB_STATE_DIR = root / "jobs"
            try:
                service = AgentService(max_workers=1)
                manifest = build_immutable_expectation_manifest(requirement=raw_requirement)
                service._ensure_case_state(
                    case_id="frozen_requirement_case",
                    instruction=raw_requirement,
                    initial_url="https://example.test",
                )
                service._update_case(
                    service.get_case_state("frozen_requirement_case"),
                    stage="intent_manifest_frozen",
                    message="manifest frozen",
                    immutable_manifest=manifest,
                )
                updated = service._ensure_case_state(
                    case_id="frozen_requirement_case",
                    instruction=wrapped_requirement,
                    initial_url="https://example.test",
                )
                recovered = _manifest_requirement_candidate(
                    manifest,
                    updated.requirement,
                    wrapped_requirement,
                )
            finally:
                service_store.AGENT_STATE_DIR = old_agent_state_dir
                service_store.CASE_STATE_DIR = old_case_state_dir
                service_store.JOB_STATE_DIR = old_job_state_dir

        self.assertEqual(raw_requirement, updated.requirement)
        self.assertEqual(raw_requirement, recovered)


    def test_case_state_initial_url_updates_when_reusing_case_id(self) -> None:
        service = AgentService(max_workers=1)
        service._ensure_case_state(
            case_id="reused_url_case",
            instruction="Open the first site.",
            initial_url="https://first.example",
        )

        updated = service._ensure_case_state(
            case_id="reused_url_case",
            instruction="Open the second site.",
            initial_url="https://second.example",
        )

        self.assertEqual("https://second.example", updated.initial_url)

    def test_running_job_can_be_cancelled_by_its_mcp_owner(self) -> None:
        started = threading.Event()
        service = AgentService(max_workers=1)

        def blocking_work(job_id: str) -> dict[str, object]:
            started.set()
            while True:
                service._raise_if_cancelled(job_id)
                time.sleep(0.01)

        response = service._start_job(
            kind="cancel_test",
            work=blocking_work,
            owner_client_id="tenant-a",
        )
        self.assertTrue(started.wait(timeout=2))

        with self.assertRaises(PermissionError):
            service.cancel_job(response.job_id, requesting_client_id="tenant-b")

        cancelled = service.cancel_job(
            response.job_id,
            requesting_client_id="tenant-a",
            reason="Stopped by test.",
        )
        future_result = service._futures[response.job_id].result(timeout=2)

        self.assertEqual("failed", cancelled.status)
        self.assertEqual(1.0, cancelled.progress)
        self.assertIsInstance(cancelled.result, dict)
        self.assertTrue(cancelled.result["cancelled"])
        self.assertFalse(cancelled.result["success"])
        self.assertEqual("Stopped by test.", cancelled.result["failure_reason"])
        self.assertTrue(future_result["cancelled"])


    def test_async_stage_is_cancelled_without_waiting_for_stage_completion(self) -> None:
        cancel_event = threading.Event()
        cleanup_ran = threading.Event()

        async def blocking_stage() -> None:
            try:
                await asyncio.sleep(30)
            finally:
                cleanup_ran.set()

        timer = threading.Timer(0.1, cancel_event.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(service_module.JobCancelledError):
                service_module._run_async(blocking_stage(), cancel_event=cancel_event)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(cleanup_ran.wait(timeout=1))

    def test_cancelling_platform_batch_also_cancels_active_child(self) -> None:
        child_started = threading.Event()
        child_ids: list[str] = []
        service = AgentService(max_workers=1)

        def blocking_platform_case(request: object, *, job_id: str) -> dict[str, object]:
            child_ids.append(job_id)
            child_started.set()
            while True:
                service._raise_if_cancelled(job_id)
                time.sleep(0.01)

        with patch.object(
            service,
            "_run_platform_full_agent_job",
            side_effect=blocking_platform_case,
        ):
            response = service.start_platform_batch_run(
                PlatformBatchRunRequest(
                    cases=[PlatformBatchCase(platform_case_id="case-a")],
                    platform_project_id="project-a",
                ),
                owner_client_id="tenant-a",
            )
            self.assertTrue(child_started.wait(timeout=2))
            service._platform_batch_parents.clear()
            cancelled = service.cancel_job(
                response.job_id,
                requesting_client_id="tenant-a",
                reason="Stop batch.",
            )
            future_result = service._futures[response.job_id].result(timeout=2)

        self.assertEqual("failed", cancelled.status)
        self.assertTrue(cancelled.result["cancelled"])
        self.assertTrue(future_result["cancelled"])
        self.assertEqual(1, len(child_ids))
        child = service.get_job_status(child_ids[0])
        self.assertEqual("failed", child.status)
        self.assertTrue(child.result["cancelled"])
        self.assertTrue(child.result["failure_reason"].startswith("Stop batch."))
        self.assertIn("解决建议：", child.result["failure_reason"])
    def test_manual_saved_plan_is_forwarded_to_generator(self) -> None:
        captured: dict[str, object] = {}

        async def fake_generator_agent(**kwargs: object) -> GeneratedTestResult:
            captured.update(kwargs)
            return GeneratedTestResult(
                success=True,
                summary="generated",
                code="import { test } from '@playwright/test';\ntest('manual', async () => {});",
                action_dsl='{"steps":[{"action":"click_text","text":"Portal"}],"notes":[]}',
            )

        service = AgentService(max_workers=1)
        service.save_plan(
            SavePlanRequest(
                case_id="manual_plan_forwarding",
                instruction="Open the portal.",
                initial_url="https://example.test",
                plan_markdown="# Approved plan\n\n- click_text Portal",
            )
        )
        with patch("agent.service.run_generator_agent", side_effect=fake_generator_agent):
            result = service.run_generator(
                GeneratorRequest(
                    case_id="manual_plan_forwarding",
                    instruction="Open the portal.",
                    initial_url="https://example.test",
                )
            )

        self.assertTrue(result.success)
        self.assertEqual("# Approved plan\n\n- click_text Portal", captured.get("approved_plan"))


class MCPAdapterTests(unittest.TestCase):
    def test_agent_package_does_not_eagerly_freeze_runtime_paths(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import agent, sys; raise SystemExit(1 if 'agent.paths' in sys.modules else 0)",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)

    def test_mcp_loads_dotenv_before_importing_service_paths(self) -> None:
        source = Path(__file__).resolve().with_name("mcp_server.py").read_text(encoding="utf-8")

        self.assertLess(source.index("load_dotenv("), source.index("from .service import"))
        self.assertIn('parents[1] / ".env"', source)

    def test_expected_mcp_tools_are_registered(self) -> None:
        import asyncio
        import inspect

        from agent.mcp_server import mcp
        from agent.mcp_server import (
            start_auto_agent_run,
            start_full_agent_run,
            start_platform_batch_auto,
        )

        tools = asyncio.run(mcp.list_tools())
        names = {tool.name for tool in tools}
        self.assertTrue(
            {
                "run_architect",
                "run_planner",
                "save_plan",
                "run_generator",
                "save_generated_code",
                "start_case_run",
                "start_suite_run",
                "start_full_agent_run",
                "start_auto_agent_run",
                "get_suite_state",
                "update_suite_items",
                "approve_suite",
                "continue_full_agent_run",
                "run_healer",
                "get_case_state",
                "get_job_status",
                "get_context_budget_status",
                "get_run_report",
                "match_route_assets",
                "cancel_job",
                "get_route_asset_library",
                "resolve_route_asset_artifacts",
                "save_route_asset",
            }.issubset(names)
        )
        _assert_import_does_not_load_streamlit("agent.service", "agent.mcp_server")
        for tool in (start_full_agent_run, start_auto_agent_run, start_platform_batch_auto):
            parameters = inspect.signature(tool).parameters
            self.assertFalse(parameters["generator_live_verify"].default)
            self.assertTrue(parameters["allow_planner_recovery_fallback"].default)
            self.assertEqual(50, parameters["auto_recovery_max_cycles"].default)
            self.assertEqual(20, parameters["recovery_max_proposals_per_failure"].default)
            self.assertEqual(50, parameters["recovery_max_stagnant_failures"].default)
            elapsed_parameter = (
                "recovery_max_elapsed_seconds"
                if tool is start_platform_batch_auto
                else "closed_loop_max_elapsed_seconds"
            )
            self.assertEqual(43200, parameters[elapsed_parameter].default)
            self.assertEqual("single_diagnostic_heal", parameters["unknown_failure_policy"].default)


if __name__ == "__main__":
    unittest.main()
