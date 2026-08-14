from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent.mcp_server import (
    get_case_state,
    get_job_status,
    start_platform_architect,
    start_platform_batch_auto,
)
from agent.service import AgentService, _INTERNAL_AUTOMATION_MESSAGE
from agent.service_schemas import JobStartResponse, JobState


class MCPTenantIsolationTests(unittest.TestCase):
    def test_job_owner_is_persisted_before_background_submission(self) -> None:
        service = AgentService(max_workers=1)
        saved: list[JobState] = []

        def capture(state: JobState) -> JobState:
            saved.append(state)
            return state

        with (
            patch("agent.service.save_job_state", side_effect=capture),
            patch.object(service._executor, "submit", return_value=Mock()),
        ):
            service._start_job(
                kind="platform_batch",
                work=lambda _job_id: {},
                owner_client_id="platform-a",
            )

        self.assertEqual("platform-a", saved[0].artifact_refs["mcp_client_id"])

    def test_authenticated_batch_job_is_owned_by_bearer_client(self) -> None:
        service = Mock()
        service.start_platform_batch_run.return_value = JobStartResponse(
            job_id="job-owned",
            status="queued",
        )

        with (
            patch("agent.mcp_server.get_access_token", return_value=SimpleNamespace(client_id="platform-a")),
            patch("agent.mcp_server.get_default_service", return_value=service),
        ):
            response = start_platform_batch_auto(
                cases=[{"platform_case_id": "case-1"}],
                platform_target_id="platform-a",
            )

        self.assertEqual("job-owned", response["job_id"])
        self.assertEqual(
            "platform-a",
            service.start_platform_batch_run.call_args.kwargs["owner_client_id"],
        )

    def test_authenticated_platform_architect_is_isolated_and_owned(self) -> None:
        service = Mock()
        service.start_architect.return_value = JobStartResponse(
            job_id="architect-owned",
            status="queued",
        )

        with (
            patch("agent.mcp_server.get_access_token", return_value=SimpleNamespace(client_id="platform-a")),
            patch("agent.mcp_server.get_default_service", return_value=service),
        ):
            response = start_platform_architect(
                instruction="Split the complete ticket purchase and refund requirement.",
                initial_url="https://example.test",
                platform_project_id="project-1",
                platform_target_id="platform-a",
                platform_environment_id="env-1",
                platform_account_id="account-1",
                max_drafts=20,
                browser_discovery_required=False,
            )

        self.assertEqual("architect-owned", response["job_id"])
        request = service.start_architect.call_args.args[0]
        self.assertTrue(request.isolated_context)
        self.assertFalse(request.browser_discovery_required)
        self.assertEqual("project-1", request.platform_project_id)
        self.assertEqual("platform-a", request.platform_target_id)
        self.assertEqual("env-1", request.platform_environment_id)
        self.assertEqual("account-1", request.platform_account_id)
        self.assertEqual("https://example.test", request.initial_url)
        self.assertEqual(20, request.max_drafts)
        self.assertEqual(
            "platform-a",
            service.start_architect.call_args.kwargs["owner_client_id"],
        )
        self.assertEqual(
            "env-1",
            service.start_architect.call_args.kwargs["artifact_refs"]["platform_environment_id"],
        )

    def test_authenticated_job_status_passes_bearer_client_identity(self) -> None:
        service = Mock()
        service.get_job_status.return_value = JobState(
            job_id="job-owned",
            kind="platform_batch",
            artifact_refs={"mcp_client_id": "platform-a"},
        )

        with (
            patch("agent.mcp_server.get_access_token", return_value=SimpleNamespace(client_id="platform-a")),
            patch("agent.mcp_server.get_default_service", return_value=service),
        ):
            response = get_job_status("job-owned")

        self.assertEqual("job-owned", response["job_id"])
        service.get_job_status.assert_called_once_with(
            "job-owned",
            include_large_artifacts=False,
            requesting_client_id="platform-a",
        )

    def test_remote_platform_client_cannot_read_agent_local_case_state(self) -> None:
        service = Mock()
        with (
            patch("agent.mcp_server.get_access_token", return_value=SimpleNamespace(client_id="platform-a")),
            patch("agent.mcp_server.get_default_service", return_value=service),
        ):
            with self.assertRaisesRegex(PermissionError, "unavailable to remote platform clients"):
                get_case_state("local-case")

        service.get_case_state.assert_not_called()

    def test_stdio_client_retains_local_case_state_tools(self) -> None:
        service = Mock()
        service.get_case_state.return_value = {"case_id": "local-case"}
        with (
            patch("agent.mcp_server.get_access_token", return_value=None),
            patch("agent.mcp_server.get_default_service", return_value=service),
        ):
            result = get_case_state("local-case")

        self.assertEqual("local-case", result["case_id"])

    def test_service_rejects_cross_tenant_and_unowned_remote_jobs(self) -> None:
        service = AgentService(max_workers=1)
        owned = JobState(
            job_id="job-owned",
            kind="platform_batch",
            artifact_refs={"mcp_client_id": "platform-a"},
        )
        unowned = JobState(job_id="job-local", kind="full_agent")

        with patch("agent.service.load_job_state", return_value=owned):
            self.assertEqual(
                "job-owned",
                service.get_job_status("job-owned", requesting_client_id="platform-a").job_id,
            )
            with self.assertRaisesRegex(PermissionError, "cannot access this job"):
                service.get_job_status("job-owned", requesting_client_id="platform-b")

        with patch("agent.service.load_job_state", return_value=unowned):
            self.assertEqual("job-local", service.get_job_status("job-local").job_id)
            with self.assertRaisesRegex(PermissionError, "cannot access this job"):
                service.get_job_status("job-local", requesting_client_id="platform-a")

    def test_remote_owner_always_receives_public_view_when_large_artifacts_are_requested(self) -> None:
        service = AgentService(max_workers=1)
        state = JobState(
            job_id="job-owned-healing",
            kind="platform_case",
            status="completed",
            error="strict mode violation: locator resolved to 3 elements",
            result={
                "success": False,
                "summary": "strict mode violation: locator resolved to 3 elements",
                "failure_reason": "Locator getByText('统一订单') is ambiguous",
                "repair_history": [{"patches": [{"repairType": "dsl_patch"}]}],
                "healing_input": {"failure": {"candidates": [1, 2, 3]}},
                "healing_outcome": {
                    "status": "INTERNAL_AUTOMATION_FAILURE",
                    "summary": "internal",
                    "maintenanceMessage": "strict mode violation",
                },
                "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            },
            artifact_refs={
                "mcp_client_id": "platform-a",
                "public_report_path": "runs/public-report.md",
                "report_path": "runs/report.md",
                "healing_input_paths": ["runs/healing-input.json"],
            },
        )

        with patch("agent.service.load_job_state", return_value=state):
            remote = service.get_job_status(
                "job-owned-healing",
                include_large_artifacts=True,
                requesting_client_id="platform-a",
            )
            local = service.get_job_status("job-owned-healing", include_large_artifacts=True)

        remote_text = str(remote.model_dump()).lower()
        self.assertNotIn("strict mode", remote_text)
        self.assertNotIn("locator", remote_text)
        self.assertNotIn("candidates", remote_text)
        self.assertTrue(remote.result["summary"].startswith(_INTERNAL_AUTOMATION_MESSAGE))
        self.assertIn("解决建议：", remote.result["summary"])
        self.assertEqual("runs/public-report.md", remote.artifact_refs["report_path"])
        self.assertIn("strict mode", local.error)
        self.assertEqual(3, len(local.result["healing_input"]["failure"]["candidates"]))


if __name__ == "__main__":
    unittest.main()
