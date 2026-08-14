from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agent import service_store
from agent.case_definition_conflict import CaseDefinitionConflict, CaseDefinitionConflictCheck
from agent.platform_mcp import PlatformRuntimeContext
from agent.platform_source import PLATFORM_SOURCE_MARKER
from agent.service import AgentService, _INTERNAL_AUTOMATION_MESSAGE
from agent.service_schemas import (
    CaseState,
    FullAgentRunRequest,
    JobState,
    PlatformBatchCase,
    PlatformBatchRunRequest,
    PlatformDirectParentCaseVersion,
    PlatformGenerationContext,
)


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


class FakePlatformHTTPGateway:
    def __init__(
        self,
        *,
        fail_save: bool = False,
        case_type: str = "",
        case_name: str = "Login smoke",
        description: str = "Log in and verify home",
        initial_source: str = "",
        run_status: str = "passed",
        run_summary: str = "1 passed",
        run_logs: str = "",
        run_assertion_failures: list[dict[str, object]] | None = None,
        duplicate_ui_case_id: str = "",
        compact_playwright_readback: bool = False,
    ) -> None:
        self.fail_save = fail_save
        self.saved_source = ""
        self.case_type = case_type
        self.case_name = case_name
        self.description = description
        self.initial_source = initial_source
        self.run_status = run_status
        self.run_summary = run_summary
        self.run_logs = run_logs
        self.run_assertion_failures = list(run_assertion_failures or [])
        self.duplicate_ui_case_id = duplicate_ui_case_id
        self.compact_playwright_readback = compact_playwright_readback
        self.calls: list[str] = []
        self.reads = 0

    async def get_ui_case(self, *, case_id: str):
        self.calls.append("get_ui_case")
        if self.duplicate_ui_case_id and case_id == self.duplicate_ui_case_id:
            return {
                "project": {"id": "project-1"},
                "case": {
                    "id": case_id,
                    "name": self.case_name,
                    "description": self.description,
                    "caseType": "playwright-ui",
                },
                "latestVersion": {"id": "ui-version", "content": "playwright source"},
            }
        self.reads += 1
        if self.reads == 1:
            payload = {
                "project": {"id": "project-1"},
                "case": {
                    "id": case_id,
                    "name": self.case_name,
                    "description": self.description,
                },
            }
            if self.case_type:
                payload["case"]["caseType"] = self.case_type
            if self.initial_source:
                payload["latestVersion"] = {
                    "id": "version-existing",
                    "content": self.initial_source,
                }
            return payload
        latest_version = {
            "id": "version-1",
            "content": self.saved_source or self.initial_source,
        }
        if self.compact_playwright_readback and self.saved_source:
            latest_version = {
                "id": "version-1",
                "content": "// compact Playwright editor view",
                "runtimeContentSha256": hashlib.sha256(
                    self.saved_source.encode("utf-8")
                ).hexdigest(),
            }
        return {
            "project": {"id": "project-1"},
            "case": {"id": case_id, "caseType": self.case_type or "playwright-ui"},
            "latestVersion": latest_version,
        }

    async def resolve_runtime_context(self, **kwargs):
        self.calls.append("resolve_runtime_context")
        return PlatformRuntimeContext(
            project_id="project-1",
            environment_id="env-1",
            account_id="account-1",
            base_url="https://target.example",
            runtime_env={
                "TEST_BASE_URL": "https://target.example",
                "TEST_AUTH_STRATEGY": "password_login",
                "TEST_USERNAME": "platform-user",
                "TEST_PASSWORD": "platform-secret",
            },
        )

    async def get_project_structure(self, *, project_id: str):
        self.calls.append("get_project_structure")
        cases = []
        if self.duplicate_ui_case_id:
            cases.append(
                {
                    "id": self.duplicate_ui_case_id,
                    "name": self.case_name,
                    "caseType": "playwright-ui",
                }
            )
        return {
            "project": {"id": project_id},
            "productLines": [{"scenarios": [{"cases": cases}]}],
        }

    async def save_ui_case_source(self, *, case_id: str, source: str, change_summary: str):
        self.calls.append("save_ui_case_source")
        if self.fail_save:
            raise RuntimeError("platform save unavailable")
        self.saved_source = source
        return {"case": {"id": case_id}, "version": {"id": "version-1"}}

    async def verify_runtime_readiness(self, **kwargs):
        self.calls.append("verify_runtime_readiness")
        return {"readiness": {"status": "ready"}}

    async def start_case_run(self, **kwargs):
        self.calls.append("start_case_run")
        return {"run": {"id": "platform-run-1", "status": self.run_status}}

    async def get_case_run(self, *, run_id: str):
        self.calls.append("get_case_run")
        return {
            "run": {
                "id": run_id,
                "status": self.run_status,
                "summary": self.run_summary,
                "logs": self.run_logs,
                "assertionFailures": self.run_assertion_failures,
            }
        }


class FakeStructuredPlatformHTTPGateway(FakePlatformHTTPGateway):
    """Platform fake exposing the native workbench-save contract."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(case_type="playwright-ui", **kwargs)
        self.saved_steps: list[dict[str, str]] = []

    async def get_ui_case(self, *, case_id: str):
        payload = await super().get_ui_case(case_id=case_id)
        if self.reads == 1:
            case = payload.get("case")
            if isinstance(case, dict):
                case["steps"] = [
                    {
                        "id": "seed-step",
                        "action": "打开页面 {{baseUrl}}",
                        "expectedResult": "目标页面应成功打开",
                    }
                ]
        elif self.reads > 1 and isinstance(payload.get("latestVersion"), dict):
            payload["latestVersion"]["id"] = "version-structured"
        return payload

    async def save_ui_case_definition(self, **kwargs: object):
        self.calls.append("save_ui_case_definition")
        self.saved_source = str(kwargs.get("source") or "")
        self.saved_steps = list(kwargs.get("steps") or [])  # type: ignore[arg-type]
        return {
            "case": {"id": str(kwargs.get("case_id") or "")},
            "version": {"id": "version-structured"},
        }


class PlatformDeliveryTests(unittest.TestCase):
    TARGET_502_FAILURE = """Runner success: False
Runner summary:
测试未通过：Error: expect(locator).not.toContainText(expected) failed
Runner stdout tail:
Received string: "502 Bad Gateway Server Response Error, Please Try Again Later Security Detection Powered By SafeLine WAF"
- unexpected value "502 Bad Gateway Server Response Error, Please Try Again Later Security Detection Powered By SafeLine WAF"
"""

    def setUp(self) -> None:
        self._definition_check_patcher = patch(
            "agent.service.detect_case_definition_conflicts",
            new=AsyncMock(return_value=CaseDefinitionConflictCheck(has_conflict=False)),
        )
        self._definition_check_patcher.start()
        self.addCleanup(self._definition_check_patcher.stop)

    def test_verified_final_source_and_native_report_are_archived(self) -> None:
        gateway = FakePlatformHTTPGateway(compact_playwright_readback=True)
        service = AgentService(max_workers=1)
        original_password = os.environ.get("TEST_PASSWORD")
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="platform-case-1",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
            platform_ephemeral=True,
        )
        internal_source = """import { test } from '@playwright/test';
import { loginWithFields } from '../helpers';
test('login', async ({ page }) => {
  await page.goto(process.env.TEST_BASE_URL!);
  await loginWithFields(page, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
    captcha: process.env.TEST_CAPTCHA || '',
  });
});
"""

        def fake_local_run(internal_request, *, job_id):
            self.assertEqual("password_login", os.environ.get("TEST_AUTH_STRATEGY"))
            self.assertEqual("platform-user", os.environ.get("TEST_USERNAME"))
            self.assertEqual("platform-secret", os.environ.get("TEST_PASSWORD"))
            self.assertEqual("fixed-captcha", os.environ.get("TEST_CAPTCHA"))
            self.assertFalse(internal_request.platform_writeback_enabled)
            return {
                "success": True,
                "summary": "local pass",
                "execution_mode": "item_runner",
                "items": [
                    {
                        "final_success": True,
                        "final_code_verified": True,
                        "generated_code": internal_source,
                    }
                ],
            }

        with ServiceStoreSandbox() as root:
            service_store.save_job_state(JobState(job_id="job-1", kind="full_agent"))
            with (
                patch.dict(
                    os.environ,
                    {
                        "TEST_CAPTCHA": "fixed-captcha",
                        "AGENT_PLATFORM_ALLOW_LOCAL_CAPTCHA_FALLBACK": "true",
                    },
                    clear=False,
                ),
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(service, "_run_full_agent_job", side_effect=fake_local_run),
            ):
                result = service._run_platform_full_agent_job(request, job_id="job-1")

            persisted_job = (root / "jobs" / "job-1.json").read_text(encoding="utf-8")
            persisted_payload = service_store.load_job_state("job-1")

        self.assertTrue(result["success"])
        self.assertTrue(result["agent_transient_state_cleaned"])
        self.assertNotIn("generated_code", result["items"][0])
        self.assertEqual("platform-run-1", result["platform_delivery"]["platform_run_id"])
        self.assertTrue(result["platform_delivery"]["platform_report_persisted"])
        self.assertIn(PLATFORM_SOURCE_MARKER, gateway.saved_source)
        self.assertIn("'{{baseUrl}}'", gateway.saved_source)
        self.assertIn("'{{username}}'", gateway.saved_source)
        self.assertIn("'{{password}}'", gateway.saved_source)
        self.assertIn('captcha: "fixed-captcha"', gateway.saved_source)
        self.assertNotIn("process.env.TEST_CAPTCHA", gateway.saved_source)
        self.assertNotIn("platform-secret", gateway.saved_source)
        self.assertNotIn("platform-secret", persisted_job)
        self.assertIsNotNone(persisted_payload)
        self.assertEqual(
            "https://target.example",
            persisted_payload.artifact_refs["platform_runtime_base_url"],
        )
        self.assertTrue(persisted_payload.artifact_refs["platform_runtime_has_username"])
        self.assertTrue(persisted_payload.artifact_refs["platform_runtime_has_password"])
        self.assertTrue(persisted_payload.artifact_refs["platform_runtime_has_captcha"])
        self.assertEqual(
            "agent_fixed_fallback",
            persisted_payload.artifact_refs["platform_runtime_captcha_source"],
        )
        self.assertNotIn("platform-secret", str(persisted_payload.artifact_refs))
        self.assertTrue(os.environ.get("TEST_PASSWORD") == original_password)
        self.assertEqual(
            [
                "get_ui_case",
                "resolve_runtime_context",
                "save_ui_case_source",
                "get_ui_case",
                "verify_runtime_readiness",
                "start_case_run",
                "get_case_run",
            ],
            gateway.calls,
        )

    def test_structured_report_steps_replace_generic_seed_step(self) -> None:
        gateway = FakeStructuredPlatformHTTPGateway()
        service = AgentService(max_workers=1)
        source = """import { test } from '@playwright/test';
test('refund', async ({ page }) => { await page.goto(process.env.TEST_BASE_URL!); });
"""
        action_dsl = json.dumps(
            {
                "steps": [
                    {"action": "click_text", "text": "购票"},
                    {"action": "click_text", "text": "退票"},
                    {"action": "expect_text_visible", "text": "已退票"},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        )

        def fake_local_run(internal_request, *, job_id):
            self.assertFalse(internal_request.platform_writeback_enabled)
            return {
                "success": True,
                "summary": "local pass",
                "execution_mode": "item_runner",
                "items": [
                    {
                        "final_success": True,
                        "final_code_verified": True,
                        "generated_code": source,
                        "action_dsl": action_dsl,
                    }
                ],
            }

        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="platform-case-structured",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
            platform_execute_after_writeback=False,
        )
        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="job-structured-steps", kind="full_agent"))
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(service, "_run_full_agent_job", side_effect=fake_local_run),
            ):
                result = service._run_platform_full_agent_job(request, job_id="job-structured-steps")

        self.assertTrue(result["success"])
        self.assertIn("save_ui_case_definition", gateway.calls)
        self.assertNotIn("save_ui_case_source", gateway.calls)
        self.assertGreater(len(gateway.saved_steps), 1)
        self.assertEqual("打开初始页面", gateway.saved_steps[0]["action"])
        self.assertIn("退票", gateway.saved_steps[2]["action"])
        self.assertEqual(gateway.saved_steps, result["platform_delivery"]["structured_report_steps"])

    def test_native_platform_failure_overrides_local_passed_terminal_status(self) -> None:
        gateway = FakePlatformHTTPGateway(
            run_status="failed",
            run_summary="Playwright run failed.",
            run_assertion_failures=[
                {"message": "ReferenceError: displayTextExactPattern is not defined", "line": 1194}
            ],
        )
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="platform-case-1",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )
        internal_source = """import { test } from '@playwright/test';
test('local-pass-native-fail', async ({ page }) => {
  await page.goto(process.env.TEST_BASE_URL!);
});
"""

        def fake_local_run(internal_request, *, job_id):
            return {
                "success": True,
                "summary": "local pass",
                "terminal_status": "PASSED",
                "execution_mode": "item_runner",
                "items": [
                    {
                        "final_success": True,
                        "final_code_verified": True,
                        "generated_code": internal_source,
                    }
                ],
            }

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="job-native-fail", kind="full_agent"))
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(service, "_run_full_agent_job", side_effect=fake_local_run),
            ):
                result = service._run_platform_full_agent_job(request, job_id="job-native-fail")

        self.assertFalse(result["success"])
        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", result["terminal_status"])
        self.assertEqual("platform_runner", result["failed_stage"])
        self.assertEqual("failed", result["platform_delivery"]["platform_run_status"])
        self.assertIn("displayTextExactPattern is not defined", result["failure_reason"])
        self.assertIn(
            "displayTextExactPattern is not defined",
            result["platform_delivery"]["platform_run_failure_detail"],
        )

    def test_unverified_local_failure_is_not_written_to_platform(self) -> None:
        gateway = FakePlatformHTTPGateway()
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="fail safely",
            platform_case_id="platform-case-1",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )
        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="job-2", kind="full_agent"))
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(
                    service,
                    "_run_full_agent_job",
                    return_value={"success": False, "summary": "runner failed", "items": []},
                ),
            ):
                result = service._run_platform_full_agent_job(request, job_id="job-2")

        self.assertFalse(result["success"])
        self.assertFalse(result["platform_delivery"]["saved"])
        self.assertNotIn("save_ui_case_source", gateway.calls)

    def test_existing_karate_version_uses_platform_native_runner_without_regeneration(self) -> None:
        source = """Feature: health

  Scenario: GET health
    Given url baseUrl
    And path 'health'
    And headers platformHeaders
    When method get
    Then status 200
"""
        gateway = FakePlatformHTTPGateway(
            case_type="karate-api",
            initial_source=source,
        )
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="karate-case-1",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="karate-existing", kind="full_agent"))
            with patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway):
                result = service._run_platform_full_agent_job(request, job_id="karate-existing")

        self.assertTrue(result["success"])
        self.assertEqual("platform_karate_api", result["execution_mode"])
        self.assertEqual("karate-api", result["platform_delivery"]["platform_case_type"])
        self.assertEqual("version-existing", result["platform_delivery"]["platform_case_version_id"])
        self.assertNotIn("save_ui_case_source", gateway.calls)
        self.assertEqual(
            [
                "get_ui_case",
                "resolve_runtime_context",
                "verify_runtime_readiness",
                "start_case_run",
                "get_case_run",
            ],
            gateway.calls,
        )

    def test_ui_like_empty_karate_shell_redirects_to_matching_ui_case(self) -> None:
        gateway = FakePlatformHTTPGateway(
            case_type="karate-api",
            case_name="登录并且进入政务门户",
            description="登录并且进入政务门户",
            duplicate_ui_case_id="existing-ui-case",
        )
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="wrong-karate-shell",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="case-type-mismatch", kind="full_agent"))
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(
                    service,
                    "_run_full_agent_job",
                    return_value={"success": False, "summary": "local UI run failed", "items": []},
                ),
            ):
                result = service._run_platform_full_agent_job(request, job_id="case-type-mismatch")

        self.assertFalse(result["success"])
        self.assertEqual(
            "wrong-karate-shell",
            result["platform_delivery"]["platform_case_redirected_from"],
        )
        self.assertEqual("existing-ui-case", result["platform_delivery"]["platform_case_id"])
        self.assertEqual(
            [
                "get_ui_case",
                "get_project_structure",
                "get_ui_case",
                "resolve_runtime_context",
            ],
            gateway.calls,
        )

    def test_karate_shell_is_planned_generated_saved_verified_and_run_by_platform(self) -> None:
        gateway = FakePlatformHTTPGateway(
            case_type="karate-api",
            description="Cover GET /health with positive and boundary API checks",
        )
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="karate-case-2",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="karate-generate", kind="full_agent"))
            with patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway):
                result = service._run_platform_full_agent_job(request, job_id="karate-generate")

        self.assertTrue(result["success"])
        self.assertTrue(result["platform_delivery"]["agent_generated"])
        self.assertTrue(result["platform_delivery"]["source_readback_verified"])
        self.assertIn("Feature:", gateway.saved_source)
        self.assertIn("Given url baseUrl", gateway.saved_source)
        self.assertIn("And headers platformHeaders", gateway.saved_source)
        self.assertNotIn("@playwright/test", gateway.saved_source)
        self.assertEqual(
            [
                "get_ui_case",
                "resolve_runtime_context",
                "save_ui_case_source",
                "get_ui_case",
                "verify_runtime_readiness",
                "start_case_run",
                "get_case_run",
            ],
            gateway.calls,
        )

    def test_failed_platform_karate_report_is_sent_to_api_failure_analyzer(self) -> None:
        source = """Feature: health
  Scenario: GET health
    Given url baseUrl
    When method get
    Then status 200
"""
        gateway = FakePlatformHTTPGateway(
            case_type="karate-api",
            initial_source=source,
            run_status="failed",
            run_summary="Karate run failed: status code was: 500, expected: 200",
            run_logs="status code was: 500, expected: 200",
        )
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="",
            platform_case_id="karate-case-3",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="karate-failed", kind="full_agent"))
            with patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway):
                result = service._run_platform_full_agent_job(request, job_id="karate-failed")

        self.assertFalse(result["success"])
        self.assertEqual("api_failure_analyzer", result["failed_stage"])
        self.assertEqual("status_code_mismatch", result["api_failure_analysis"]["category"])
        self.assertEqual(
            "status_code_mismatch",
            result["platform_delivery"]["api_failure_analysis"]["category"],
        )

    def test_definition_conflict_continues_with_steps_and_expected_priority(self) -> None:
        gateway = FakePlatformHTTPGateway()
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction=(
                "请为以下平台用例生成测试代码。\n\n"
                "## 用例信息\n"
                "名称：登录并且进入政务门户\n"
                "描述：\n"
                "登录后应进入政务门户。\n\n"
                "## 前置条件\n"
                "用户可以打开登录页。\n\n"
                "## 步骤与预期\n"
                "1. 步骤：登录\n"
                "   预期：门户选择出现。\n"
                "2. 步骤：点击运营门户\n"
                "   预期：进入运营门户页面。\n\n"
                "## 生成约束\n"
                "从平台环境的初始 URL 开始。"
            ),
            platform_case_id="platform-case-conflict",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
        )
        conflict = CaseDefinitionConflictCheck(
            has_conflict=True,
            summary="最终门户目标不一致",
            conflicts=[
                CaseDefinitionConflict(
                    left="名称",
                    right="步骤 2",
                    reason="名称要求进入政务门户，但步骤要求进入运营门户，且没有过渡条件",
                )
            ],
        )

        downstream_result = {
            "success": False,
            "summary": "Planner continued with the prioritized case instruction.",
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "Planner",
            "failure_reason": "Planner did not produce a test plan.",
        }

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="definition-conflict", kind="full_agent"))
            with patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway):
                with patch(
                    "agent.service.detect_case_definition_conflicts",
                    new=AsyncMock(return_value=conflict),
                ):
                    with patch.object(
                        service,
                        "_run_full_agent_job",
                        return_value=downstream_result,
                    ) as run_auto:
                        result = service._run_platform_full_agent_job(request, job_id="definition-conflict")
            job = service.get_job_status("definition-conflict", include_large_artifacts=True)

        self.assertFalse(result["success"])
        self.assertEqual("Planner", result["failed_stage"])
        self.assertNotEqual("CASE_DEFINITION_CONFLICT", result.get("terminal_status"))
        self.assertEqual("", result["platform_delivery"].get("platform_run_id", ""))
        self.assertFalse(result["platform_delivery"]["saved"])
        self.assertFalse(result["platform_delivery"]["executed"])
        self.assertEqual(["get_ui_case", "resolve_runtime_context"], gateway.calls)
        run_auto.assert_called_once()
        effective_request = run_auto.call_args.args[0]
        self.assertIn("<case_definition_execution_policy=steps_and_expected_over_description>", effective_request.instruction)
        self.assertLess(
            effective_request.instruction.index("点击运营门户"),
            effective_request.instruction.index("原始描述"),
        )
        self.assertIn("进入运营门户页面", effective_request.instruction)
        self.assertIn("登录后应进入政务门户", effective_request.instruction)
        self.assertEqual(
            "conflict_resolved_by_priority",
            job.artifact_refs["case_definition_validation"],
        )

    def test_definition_validation_connection_failure_defers_to_pipeline(self) -> None:
        gateway = FakePlatformHTTPGateway()
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="Open the requested business page and verify it.",
            platform_case_id="platform-case-validation-recovery",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
            platform_ephemeral=False,
        )
        downstream_result = {
            "success": False,
            "summary": "Planner continued and produced a downstream diagnostic.",
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "Planner",
            "failure_reason": "Planner did not produce a test plan.",
        }

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="definition-recovery", kind="full_agent"))
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch(
                    "agent.service.detect_case_definition_conflicts",
                    new=AsyncMock(side_effect=RuntimeError("Connection error.")),
                ),
                patch.object(service, "_run_full_agent_job", return_value=downstream_result) as run_auto,
            ):
                result = service._run_platform_full_agent_job(request, job_id="definition-recovery")

            job = service.get_job_status("definition-recovery", include_large_artifacts=True)

        run_auto.assert_called_once()
        self.assertFalse(result["success"])
        self.assertEqual("Planner", result["failed_stage"])
        self.assertEqual(
            "deferred_to_pipeline",
            job.artifact_refs["case_definition_validation"],
        )
        self.assertIn(
            "Planner、Generator、不可变 Manifest 与 Runner",
            "\n".join(event.message for event in job.events),
        )

    def test_batch_continues_after_definition_conflict_when_stop_on_failure_is_enabled(self) -> None:
        service = AgentService(max_workers=1)
        request = PlatformBatchRunRequest(
            cases=[
                PlatformBatchCase(platform_case_id="platform-case-conflict"),
                PlatformBatchCase(platform_case_id="platform-case-next"),
            ],
            platform_target_id="desktop-a",
            stop_on_failure=True,
        )
        seen: list[str] = []

        def fake_child(child_request, *, job_id):
            seen.append(child_request.platform_case_id)
            if child_request.platform_case_id == "platform-case-conflict":
                return {
                    "success": False,
                    "summary": "用例定义冲突，当前用例未执行。",
                    "terminal_status": "CASE_DEFINITION_CONFLICT",
                    "failed_stage": "case_definition_conflict",
                    "failure_reason": "用例定义冲突：名称 与 步骤 2：政务门户与运营门户目标不同。",
                    "failure_category": "case_definition_conflict",
                    "definition_conflicts": [
                        {"left": "名称", "right": "步骤 2", "reason": "门户目标不同"}
                    ],
                    "platform_delivery": {"saved": False, "executed": False},
                }
            return {
                "success": True,
                "summary": "passed",
                "platform_delivery": {
                    "platform_case_version_id": "version-next",
                    "platform_run_id": "run-next",
                    "platform_run_status": "passed",
                    "platform_report_persisted": True,
                },
            }

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="batch-definition-conflict", kind="platform_batch"))
            with patch.object(service, "_run_platform_full_agent_job", side_effect=fake_child):
                result = service._run_platform_batch_job(request, job_id="batch-definition-conflict")

        self.assertEqual(["platform-case-conflict", "platform-case-next"], seen)
        self.assertEqual(2, result["executed"])
        self.assertFalse(result["stopped_early"])
        self.assertEqual("case_definition_conflict", result["cases"][0]["failure_category"])
        self.assertIn("名称 与 步骤 2", result["cases"][0]["failure_reason"])
        self.assertEqual("", result["cases"][0]["platform_run_id"])
        self.assertTrue(result["cases"][1]["success"])

    def test_batch_runs_each_platform_case_sequentially_and_returns_platform_ids(self) -> None:
        service = AgentService(max_workers=1)
        request = PlatformBatchRunRequest(
            cases=[
                PlatformBatchCase(platform_case_id="platform-case-1", case_id="legacy-local-case"),
                PlatformBatchCase(platform_case_id="platform-case-2", instruction="second case"),
            ],
            platform_target_id="desktop-a",
            browser_headless=True,
        )
        seen: list[str] = []
        local_case_ids: list[str] = []
        child_browser_modes: list[bool | None] = []
        child_owner_ids: list[str] = []
        mirrored_progress: list[tuple[str, float]] = []
        mirrored_runtime: list[dict[str, object]] = []
        parent_partial_case_counts: list[int] = []

        def fake_child(child_request, *, job_id):
            parent_before_child = service_store.load_job_state("batch-job")
            assert parent_before_child is not None
            parent_partial_case_counts.append(
                len((parent_before_child.result or {}).get("cases") or [])
            )
            seen.append(child_request.platform_case_id)
            local_case_ids.append(child_request.case_id)
            child_browser_modes.append(child_request.browser_headless)
            child = service_store.load_job_state(job_id)
            assert child is not None
            child_owner_ids.append(str(child.artifact_refs.get("mcp_client_id") or ""))
            service._update_job(
                job_id,
                stage="planner",
                progress=0.5,
                message="Planner is running.",
                artifact_refs={
                    "platform_case_id": child_request.platform_case_id,
                    "platform_runtime_auth_strategy": "password_login",
                    "platform_runtime_has_username": True,
                    "platform_runtime_has_password": True,
                },
            )
            parent = service_store.load_job_state("batch-job")
            assert parent is not None
            mirrored_progress.append((parent.current_stage, parent.progress))
            mirrored_runtime.append(
                {
                    key: value
                    for key, value in parent.artifact_refs.items()
                    if key.startswith("platform_runtime_")
                }
            )
            index = len(seen)
            return {
                "success": True,
                "summary": "passed",
                "platform_delivery": {
                    "platform_case_version_id": f"version-{index}",
                    "platform_run_id": f"run-{index}",
                    "platform_run_status": "passed",
                    "platform_report_persisted": True,
                },
            }

        with ServiceStoreSandbox():
            service_store.save_job_state(
                JobState(
                    job_id="batch-job",
                    kind="platform_batch",
                    artifact_refs={"mcp_client_id": "desktop-a"},
                )
            )
            with patch.object(service, "_run_platform_full_agent_job", side_effect=fake_child):
                result = service._run_platform_batch_job(request, job_id="batch-job")

        self.assertTrue(result["success"])
        self.assertEqual(["platform-case-1", "platform-case-2"], seen)
        self.assertTrue(all(case_id.startswith("job_") and case_id.endswith("_local") for case_id in local_case_ids))
        self.assertNotIn("legacy-local-case", local_case_ids)
        self.assertEqual([True, True], child_browser_modes)
        self.assertEqual(["desktop-a", "desktop-a"], child_owner_ids)
        self.assertEqual([0, 1], parent_partial_case_counts)
        self.assertEqual(
            [("platform_batch:planner", 0.25), ("platform_batch:planner", 0.75)],
            mirrored_progress,
        )
        self.assertTrue(all(item["platform_runtime_has_password"] for item in mirrored_runtime))
        self.assertTrue(all(item["platform_runtime_has_username"] for item in mirrored_runtime))
        self.assertEqual(["run-1", "run-2"], [item["platform_run_id"] for item in result["cases"]])
        self.assertTrue(all(item["platform_report_persisted"] for item in result["cases"]))

    def test_batch_forwards_only_mcp_supplied_generation_context_to_child(self) -> None:
        source = "// pinned parent source\n"
        generation_context = PlatformGenerationContext(
            target_platform_case_id="platform-case-c",
            target_case_in_graph=True,
            project_case_graph_updated_at="2026-08-03T08:00:00.000Z",
            direct_parent_case_versions=[
                PlatformDirectParentCaseVersion(
                    platform_case_id="platform-case-b",
                    platform_case_version_id="platform-case-b-v2",
                    version_number=2,
                    name="登录政务门户",
                    source_content=source,
                    source_content_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
                )
            ],
        )
        request = PlatformBatchRunRequest(
            cases=[
                PlatformBatchCase(
                    platform_case_id="platform-case-c",
                    generation_context=generation_context,
                )
            ],
            platform_project_id="project-1",
            platform_target_id="desktop-a",
        )
        captured: list[PlatformGenerationContext] = []

        def fake_child(child_request, *, job_id):
            captured.append(child_request.generation_context)
            return {
                "success": True,
                "summary": "passed",
                "platform_delivery": {
                    "platform_case_version_id": "version-c",
                    "platform_run_id": "run-c",
                    "platform_run_status": "passed",
                    "platform_report_persisted": True,
                },
            }

        with ServiceStoreSandbox():
            service = AgentService(max_workers=1)
            service_store.save_job_state(
                JobState(job_id="batch-generation-context", kind="platform_batch")
            )
            with patch.object(service, "_run_platform_full_agent_job", side_effect=fake_child):
                result = service._run_platform_batch_job(
                    request,
                    job_id="batch-generation-context",
                )

        self.assertTrue(result["success"])
        self.assertEqual(1, len(captured))
        self.assertEqual("platform-case-b-v2", captured[0].direct_parent_case_versions[0].platform_case_version_id)
        self.assertEqual(source, captured[0].direct_parent_case_versions[0].source_content)

    def test_platform_batch_never_reports_passed_for_a_failed_native_run(self) -> None:
        service = AgentService(max_workers=1)
        request = PlatformBatchRunRequest(
            cases=[PlatformBatchCase(platform_case_id="platform-case-1")],
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="batch-native-fail", kind="platform_batch"))
            with patch.object(
                service,
                "_run_platform_full_agent_job",
                return_value={
                    "success": False,
                    "summary": "local passed but native run failed",
                    "terminal_status": "PASSED",
                    "failed_stage": "platform_runner",
                    "failure_reason": "Playwright run failed.",
                    "platform_delivery": {
                        "platform_run_status": "failed",
                        "platform_report_persisted": True,
                    },
                },
            ):
                result = service._run_platform_batch_job(request, job_id="batch-native-fail")

        failed = result["cases"][0]
        self.assertFalse(result["success"])
        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", failed["terminal_status"])
        self.assertEqual("platform_runner", failed["failed_stage"])

    def test_platform_batch_returns_concise_chinese_target_502_failure(self) -> None:
        service = AgentService(max_workers=1)
        request = PlatformBatchRunRequest(
            cases=[PlatformBatchCase(platform_case_id="platform-case-1")],
            platform_target_id="desktop-a",
        )

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="batch-502", kind="platform_batch"))
            with patch.object(
                service,
                "_run_platform_full_agent_job",
                return_value={
                    "success": False,
                    "summary": "平台单用例 Auto 未通过。",
                    "failed_stage": "Runner",
                    "failure_reason": self.TARGET_502_FAILURE,
                    "platform_delivery": {},
                },
            ):
                result = service._run_platform_batch_job(request, job_id="batch-502")

        failed = result["cases"][0]
        self.assertFalse(result["success"])
        self.assertEqual("target_environment_http_error", failed["failure_category"])
        self.assertEqual(502, failed["target_http_status"])
        self.assertIn("目标站点访问失败", failed["failure_reason"])
        self.assertIn("不是 Playwright 脚本、账号密码或验证码错误", failed["failure_reason"])
        self.assertNotIn("Runner stdout tail", failed["failure_reason"])
        self.assertNotIn("expect(locator)", result["summary"])

    def test_platform_batch_result_firewall_hides_runner_stack_from_public_fields(self) -> None:
        service = AgentService(max_workers=1)
        request = PlatformBatchRunRequest(
            cases=[PlatformBatchCase(platform_case_id="platform-case-1")],
            platform_target_id="desktop-a",
        )
        raw = "Runner exit code: 1\nStructuredRunnerError: stack at M:/local/test.spec.ts"

        with ServiceStoreSandbox():
            service_store.save_job_state(JobState(job_id="batch-firewall", kind="platform_batch"))
            with patch.object(
                service,
                "_run_platform_full_agent_job",
                return_value={
                    "success": False,
                    "summary": "平台单用例 Auto 未通过。",
                    "failed_stage": "Runner",
                    "failure_reason": raw,
                    "platform_delivery": {},
                    "items": [{"final_success": False, "execution_audit": {}}],
                },
            ):
                result = service._run_platform_batch_job(request, job_id="batch-firewall")

        failed = result["cases"][0]
        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", failed["failed_stage"])
        self.assertNotIn("StructuredRunnerError", failed["failure_reason"])
        self.assertNotIn("M:/local", failed["failure_reason"])
        self.assertEqual(raw, failed["execution_audit"]["raw_runner_failure"])

    def test_remote_internal_contract_failure_hides_capture_diagnostics(self) -> None:
        service = AgentService(max_workers=1)
        raw_gap = "本次业务对象捕获证据（capture_order_number）"
        with ServiceStoreSandbox():
            service_store.save_job_state(
                JobState(
                    job_id="job-contract-firewall",
                    kind="platform_case",
                    status="completed",
                    artifact_refs={"mcp_client_id": "platform-client"},
                    result={
                        "success": False,
                        "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                        "failure_category": "internal_automation_failure",
                        "summary": "自动化引擎执行异常，请联系平台维护人员。",
                        "failure_reason": "自动化引擎执行异常，请联系平台维护人员。",
                        "semantic_contract_gaps": [raw_gap],
                        "context_data_flow": {
                            "producers": [],
                            "consumers": [{"contextKey": "createdOrderNumber"}],
                        },
                        "execution_audit": {
                            "action_dsl": '{"action":"capture_order_number"}',
                            "sourceType": "network-response",
                        },
                        "report_steps": [{"action": "capture_order_number"}],
                        "platform_delivery": {
                            "reason": "用例业务动作覆盖校验失败：缺少 sourceType/sourceRef/evidenceRef",
                            "platform_run_failure_detail": "internal stack",
                        },
                    },
                    events=[
                        service_store.event(
                            "generator",
                            "Generator finished. 上下文预算：最新 Generator prompt ~53234 tokens。",
                        )
                    ],
                )
            )

            public = service.get_job_status(
                "job-contract-firewall",
                requesting_client_id="platform-client",
            )

        serialized = json.dumps(public.model_dump(mode="json"), ensure_ascii=False)
        self.assertNotIn(raw_gap, serialized)
        self.assertNotIn("sourceType", serialized)
        self.assertNotIn("createdOrderNumber", serialized)
        self.assertNotIn("internal stack", serialized)
        self.assertNotIn("Generator finished", serialized)
        self.assertNotIn("上下文预算", serialized)
        self.assertTrue(public.result["failure_reason"].startswith(_INTERNAL_AUTOMATION_MESSAGE))
        self.assertIn("解决建议：", public.result["failure_reason"])

    def test_remote_job_view_compacts_target_502_but_preserves_internal_diagnostic(self) -> None:
        service = AgentService(max_workers=1)
        with ServiceStoreSandbox():
            service_store.save_job_state(
                JobState(
                    job_id="job-502-view",
                    kind="platform_case",
                    status="completed",
                    error=self.TARGET_502_FAILURE,
                    result={
                        "success": False,
                        "summary": "平台单用例 Auto 未通过。",
                        "failure_reason": self.TARGET_502_FAILURE,
                    },
                    artifact_refs={"failure_reason": self.TARGET_502_FAILURE},
                    events=[service_store.event("runner", self.TARGET_502_FAILURE, level="error")],
                )
            )

            remote_view = service.get_job_status("job-502-view", include_large_artifacts=False)
            internal_view = service.get_job_status("job-502-view", include_large_artifacts=True)

        self.assertIn("目标站点访问失败", remote_view.error)
        self.assertNotIn("Runner stdout tail", remote_view.error)
        self.assertEqual(502, remote_view.result["target_http_status"])
        self.assertNotIn("expect(locator)", remote_view.events[0].message)
        self.assertIn("Runner stdout tail", internal_view.error)
        self.assertIn("expect(locator)", internal_view.result["failure_reason"])

    def test_platform_ephemeral_suite_items_use_job_scoped_case_ids(self) -> None:
        service = AgentService(max_workers=1)
        shared = {
            "instruction": "click submit",
            "suite_id": "suite-shared",
            "item_id": "route-shared",
        }

        first = service._full_agent_case_id(
            request=FullAgentRunRequest(
                instruction="run",
                case_id="job-one-local",
                platform_case_id="platform-case",
                platform_ephemeral=True,
            ),
            **shared,
        )
        second = service._full_agent_case_id(
            request=FullAgentRunRequest(
                instruction="run",
                case_id="job-two-local",
                platform_case_id="platform-case",
                platform_ephemeral=True,
            ),
            **shared,
        )

        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("job-one-local-"))
        self.assertTrue(second.startswith("job-two-local-"))

    def test_platform_ephemeral_case_skips_architect_and_preserves_case_scope(self) -> None:
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="Log in and verify the government portal workbench.",
            case_id="platform-job-local",
            platform_case_id="platform-case-1",
            platform_ephemeral=True,
        )
        item_result = {
            "case_id": "platform-job-local",
            "instruction": request.instruction,
            "final_success": True,
            "final_code_verified": True,
            "generated_code": "import { test } from '@playwright/test';",
        }

        with ServiceStoreSandbox() as root:
            service_store.save_job_state(
                JobState(job_id="platform-single", kind="platform_case")
            )
            with (
                patch.object(service, "run_architect") as architect,
                patch.object(service, "_run_full_agent_item", return_value=item_result) as run_item,
                patch.object(
                    service,
                    "_write_full_agent_report_and_update_job",
                    return_value=root / "report.md",
                ),
            ):
                result = service._run_full_agent_job(request, job_id="platform-single")

            job = service_store.load_job_state("platform-single")

        architect.assert_not_called()
        self.assertEqual("platform_single_case", result["execution_mode"])
        self.assertEqual(1, len(result["items"]))
        self.assertTrue(result["success"])
        self.assertEqual(request.instruction, run_item.call_args.kwargs["instruction"])
        self.assertEqual("platform-job-local", run_item.call_args.kwargs["case_id"])
        self.assertIsNotNone(job)
        self.assertEqual("single_case", job.artifact_refs["platform_execution_mode"])

    def test_platform_cleanup_removes_job_scoped_specs_and_runner_outputs(self) -> None:
        service = AgentService(max_workers=1)
        with ServiceStoreSandbox(), tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            generated = root / "generated"
            outputs = root / "test-results"
            runs = root / "runs"
            generated.mkdir()
            outputs.mkdir()
            runs.mkdir()
            case_id = "job-child-local-segment"
            spec = generated / f"{case_id}.spec.ts"
            output = outputs / f"20260714-120000-{case_id}"
            spec.write_text("test", encoding="utf-8")
            output.mkdir()
            (output / "trace.zip").write_text("trace", encoding="utf-8")
            service_store.save_job_state(
                JobState(
                    job_id="cleanup-job",
                    kind="platform_case",
                    artifact_refs={
                        "mcp_client_id": "desktop-a",
                        "local_debug_path": "private",
                        "browser_headless_requested": True,
                        "browser_headless_effective": True,
                        "browser_headed_effective": False,
                        "browser_force_headed": False,
                    },
                )
            )

            with (
                patch("agent.service.GENERATED_TEST_DIR", generated),
                patch("agent.service.TEST_RESULTS_DIR", outputs),
                patch("agent.service.RUNS_DIR", runs),
            ):
                service._cleanup_platform_transient_result(
                    {"case_id": "parent-local", "items": [{"case_id": case_id}]},
                    job_id="cleanup-job",
                    initial_url="https://target.example",
                )
            cleaned_job = service_store.load_job_state("cleanup-job")
            self.assertEqual("desktop-a", cleaned_job.artifact_refs["mcp_client_id"])
            self.assertNotIn("local_debug_path", cleaned_job.artifact_refs)
            self.assertTrue(cleaned_job.artifact_refs["browser_headless_effective"])
            self.assertFalse(cleaned_job.artifact_refs["browser_headed_effective"])

            self.assertFalse(spec.exists())
            self.assertFalse(output.exists())

    def test_callback_exception_still_removes_platform_mode_case_state(self) -> None:
        gateway = FakePlatformHTTPGateway(fail_save=True)
        service = AgentService(max_workers=1)
        request = FullAgentRunRequest(
            instruction="safe cleanup",
            case_id="local-case",
            platform_case_id="platform-case-1",
            platform_writeback_required=True,
            platform_target_id="desktop-a",
            platform_ephemeral=True,
        )
        local_result = {
            "success": True,
            "summary": "local pass",
            "case_id": "local-case",
            "execution_mode": "item_runner",
            "items": [
                {
                    "case_id": "local-case",
                    "instruction": "safe cleanup",
                    "final_success": True,
                    "final_code_verified": True,
                    "generated_code": "import { test } from '@playwright/test'; test('ok', async () => {});",
                }
            ],
        }
        with ServiceStoreSandbox() as root:
            service_store.save_job_state(
                JobState(job_id="job-cleanup", kind="full_agent", case_id="local-case")
            )
            service_store.save_case_state(
                CaseState(case_id="local-case", initial_url="https://target.example")
            )
            with (
                patch("agent.service.PlatformHTTPGateway.from_environment", return_value=gateway),
                patch.object(service, "_run_full_agent_job", return_value=local_result),
            ):
                with self.assertRaisesRegex(RuntimeError, "platform save unavailable"):
                    service._run_platform_full_agent_job(request, job_id="job-cleanup")

            self.assertFalse((root / "cases" / "local-case").exists())


if __name__ == "__main__":
    unittest.main()
