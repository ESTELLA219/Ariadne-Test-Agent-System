from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent import service_store
from agent.platform_mcp import PlatformMCPGateway
from agent.platform_resolver import PlatformTarget
from agent.schemas import GeneratedTestResult
from agent.service import AgentService
from agent.service_schemas import (
    FullAgentRunRequest,
    GeneratorRequest,
    JobStartResponse,
    SaveGeneratedCodeRequest,
)


class FakePlatformGateway:
    def __init__(self, *, fail_save: bool = False) -> None:
        self.fail_save = fail_save
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def list_projects(self):
        self.calls.append(("list_projects", {}))
        return {"projects": []}

    async def get_project_structure(self, *, project_id: str):
        self.calls.append(("get_project_structure", {"project_id": project_id}))
        return {}

    async def create_ui_case(self, **kwargs):
        self.calls.append(("create_ui_case", kwargs))
        return {"case": {"id": "platform-case-1"}}

    async def save_ui_case_source(self, **kwargs):
        self.calls.append(("save_ui_case_source", kwargs))
        if self.fail_save:
            raise RuntimeError("platform unavailable")
        return {"caseId": kwargs["case_id"], "versionNumber": 1}

    async def get_ui_case(self, *, case_id: str):
        self.calls.append(("get_ui_case", {"case_id": case_id}))
        return {"case": {"id": case_id}}


class ServiceStoreSandbox:
    def __init__(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_dirs = (
            service_store.AGENT_STATE_DIR,
            service_store.CASE_STATE_DIR,
            service_store.JOB_STATE_DIR,
        )

    def __enter__(self):
        service_store.AGENT_STATE_DIR = self.root
        service_store.CASE_STATE_DIR = self.root / "cases"
        service_store.JOB_STATE_DIR = self.root / "jobs"
        return self.root

    def __exit__(self, exc_type, exc, traceback):
        (
            service_store.AGENT_STATE_DIR,
            service_store.CASE_STATE_DIR,
            service_store.JOB_STATE_DIR,
        ) = self.old_dirs
        self.temp.cleanup()


class PlatformGatewayMappingTests(unittest.TestCase):
    def test_gateway_maps_platform_tools(self) -> None:
        gateway = PlatformMCPGateway(platform_root=Path.cwd(), command="unused")
        calls: list[tuple[str, dict[str, object]]] = []

        async def fake_call(tool_name: str, arguments: dict[str, object]):
            calls.append((tool_name, arguments))
            if tool_name == "create_ui_case":
                return {"case": {"id": "case-1"}}
            return {"ok": True}

        gateway._call_tool = fake_call  # type: ignore[method-assign]
        asyncio.run(gateway.list_projects())
        asyncio.run(gateway.get_project_structure(project_id="project-1"))
        asyncio.run(gateway.create_ui_case(scenario_id="scenario-1", name="Smoke"))
        asyncio.run(
            gateway.save_ui_case_source(
                case_id="case-1",
                source="test('smoke', async () => {});",
                change_summary="generated",
            )
        )
        asyncio.run(gateway.get_ui_case(case_id="case-1"))

        self.assertEqual(
            [
                ("list_projects", {}),
                ("get_project_structure", {"projectId": "project-1"}),
                ("create_ui_case", {"scenarioId": "scenario-1", "name": "Smoke"}),
                (
                    "save_ui_case_source",
                    {
                        "caseId": "case-1",
                        "source": "test('smoke', async () => {});",
                        "changeSummary": "generated",
                    },
                ),
                ("get_ui_case", {"caseId": "case-1"}),
            ],
            calls,
        )


class AgentServicePlatformWritebackTests(unittest.TestCase):
    def _run_generator(self, gateway: FakePlatformGateway, request: GeneratorRequest):
        service = AgentService(max_workers=1, platform_mcp=gateway)
        with (
            patch(
                "agent.service.run_generator_agent",
                return_value=GeneratedTestResult(
                    success=True,
                    code="import { test } from '@playwright/test';\n",
                    summary="Generated",
                ),
            ),
            patch("agent.service.save_run_artifact") as save_artifact,
            patch("agent.service.save_case"),
        ):
            save_artifact.return_value.run_id = "run-1"
            save_artifact.return_value.run_dir = Path("run-1")
            result = service.run_generator(request)
        return service, result

    def test_disabled_writeback_preserves_original_generator_path(self) -> None:
        gateway = FakePlatformGateway()
        with ServiceStoreSandbox():
            _, result = self._run_generator(
                gateway,
                GeneratorRequest(instruction="Local only", case_id="local-case"),
            )

        self.assertTrue(result.success)
        self.assertEqual([], gateway.calls)

    def test_generator_creates_platform_case_then_saves_source(self) -> None:
        gateway = FakePlatformGateway()
        with ServiceStoreSandbox():
            service, result = self._run_generator(
                gateway,
                GeneratorRequest(
                    instruction="Refund UI smoke",
                    case_id="local-case",
                    platform_scenario_id="scenario-1",
                    platform_writeback_enabled=True,
                ),
            )
            state = service.get_case_state("local-case")

        self.assertTrue(result.success)
        self.assertEqual("platform-case-1", state.platform_writeback_case_id)
        self.assertEqual("create_ui_case", gateway.calls[0][0])
        self.assertEqual("save_ui_case_source", gateway.calls[1][0])

    def test_platform_save_failure_does_not_fail_local_generation(self) -> None:
        gateway = FakePlatformGateway(fail_save=True)
        with ServiceStoreSandbox():
            service, result = self._run_generator(
                gateway,
                GeneratorRequest(
                    instruction="Refund UI smoke",
                    case_id="local-case",
                    platform_writeback_case_id="platform-existing",
                    platform_writeback_enabled=True,
                ),
            )
            state = service.get_case_state("local-case")

        self.assertTrue(result.success)
        self.assertTrue(
            any(event.level == "warning" and "local result remains available" in event.message for event in state.events)
        )

    def test_start_generator_accepts_platform_scenario_without_changing_case_resolution(self) -> None:
        gateway = FakePlatformGateway()
        with ServiceStoreSandbox():
            service = AgentService(max_workers=1, platform_mcp=gateway)
            with patch.object(
                service,
                "_start_job",
                return_value=JobStartResponse(job_id="job-1", status="queued", case_id="local-case"),
            ):
                response = service.start_generator(
                    GeneratorRequest(
                        instruction="Smoke",
                        case_id="local-case",
                        platform_scenario_id="scenario-1",
                        platform_writeback_enabled=True,
                    )
                )

        self.assertEqual("local-case", response.case_id)
        self.assertEqual([], gateway.calls)

    def test_manual_code_save_adds_platform_version(self) -> None:
        gateway = FakePlatformGateway()
        with ServiceStoreSandbox():
            service = AgentService(max_workers=1, platform_mcp=gateway)
            with patch("agent.service.save_case"):
                state = service.save_generated_code(
                    SaveGeneratedCodeRequest(
                        case_id="local-case",
                        generated_code="// edited source\n",
                        platform_writeback_case_id="platform-existing",
                        platform_writeback_enabled=True,
                    )
                )

        self.assertEqual("platform-existing", state.platform_writeback_case_id)
        self.assertEqual("save_ui_case_source", gateway.calls[0][0])

    def test_auto_resolution_preserves_fixed_local_case_id(self) -> None:
        gateway = FakePlatformGateway()
        service = AgentService(max_workers=1, platform_mcp=gateway)
        request = FullAgentRunRequest(
            instruction="Create UI automation",
            case_id="case-fixed",
            platform_writeback_enabled=True,
            platform_auto_resolve=True,
        )
        with patch(
            "agent.service.resolve_platform_target",
            return_value=PlatformTarget(
                project_id="project-1",
                project_name="Platform",
                product_line_id="line-1",
                product_line_name="Cases",
                scenario_id="scenario-1",
                scenario_name="UI",
            ),
        ):
            resolved, target = service._resolve_platform_target_for_full_run(request)

        self.assertEqual("case-fixed", resolved.case_id)
        self.assertEqual("project-1", resolved.platform_project_id)
        self.assertEqual("scenario-1", target.scenario_id)


if __name__ == "__main__":
    unittest.main()
