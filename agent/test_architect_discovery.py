from __future__ import annotations

import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage

from agent.architect import _build_architect_message, _parse_architect_payload
from agent.architect_discovery import _direct_discovery_landing_url, discover_page_facts
from agent.architect_discovery import PageDiscoveryResult
from agent.browser_preflight import BrowserPreflightResult, _preflight_tool_timeout_seconds
from agent.mcp_client import _temporary_playwright_secrets_file, build_playwright_mcp_config
from agent.schemas import TestTask
from agent.orchestrator import _case_split_browser_error_zh, run_architect_agent
from agent.planner_setup import PlannerSetupResult


class _FakeGraph:
    def __init__(self, payload: dict[str, object] | str) -> None:
        self.payload = payload
        self.initial_state: dict[str, object] | None = None

    async def ainvoke(self, initial_state: dict[str, object], _config: dict[str, object]) -> dict[str, object]:
        self.initial_state = initial_state
        content = self.payload if isinstance(self.payload, str) else json.dumps(self.payload, ensure_ascii=False)
        return {
            "messages": [*initial_state["messages"], AIMessage(content=content)],
            "steps": ["browser facts collected"],
        }


class _FakeModel:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    async def ainvoke(self, _messages):
        return AIMessage(content=json.dumps(self.payload, ensure_ascii=False))


class ArchitectDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_case_split_navigation_has_a_longer_timeout_for_slow_test_environments(self) -> None:
        self.assertEqual(
            120,
            _preflight_tool_timeout_seconds("Case split discovery", "browser_navigate"),
        )

    def test_task_group_error_is_unwrapped_for_testers(self) -> None:
        error = ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [
                RuntimeError('Failed to load init page "case_split_init_page.cjs": Unexpected token'),
                RuntimeError("no running event loop"),
            ],
        )
        message = _case_split_browser_error_zh(error)
        self.assertNotIn("TaskGroup", message)
        self.assertNotIn("event loop", message)
        self.assertIn("初始化脚本加载失败", message)

    def test_event_loop_cleanup_error_is_presented_as_a_restart_action(self) -> None:
        message = _case_split_browser_error_zh(RuntimeError("no running event loop"))
        self.assertNotIn("event loop", message)
        self.assertIn("重启 Agent MCP 服务", message)

    def test_css_selector_error_is_not_mislabeled_as_init_script_failure(self) -> None:
        message = _case_split_browser_error_zh(
            RuntimeError('Unexpected token 政 while parsing css selector "政务门户"')
        )
        self.assertNotIn("初始化脚本", message)
        self.assertIn("页面元素", message)

    def test_digital_rural_platform_defaults_to_workbench_without_route_reuse(self) -> None:
        self.assertEqual(
            "https://test-platform.example.com:60002/#/workbench/index",
            _direct_discovery_landing_url(
                "https://test-platform.example.com:60002",
                "测试系统可用性",
            ),
        )
        self.assertEqual(
            "https://unrelated.example/home",
            _direct_discovery_landing_url("https://unrelated.example/home", "测试系统可用性"),
        )

    async def test_platform_case_split_opens_a_visible_browser(self) -> None:
        observed: dict[str, object] = {}

        @asynccontextmanager
        async def fake_session(
            *,
            headless=None,
            secrets=None,
            storage_state="",
            init_page="",
            process_env=None,
        ):
            observed["headless"] = headless
            observed["secret_names"] = sorted((secrets or {}).keys())
            observed["storage_state"] = storage_state
            observed["init_page"] = init_page
            observed["process_env_keys"] = sorted((process_env or {}).keys())
            observed["landing_url"] = (process_env or {}).get("CASE_SPLIT_LANDING_URL")
            yield type("MCP", (), {"tools": [], "connected": True, "tool_names": []})()

        task = TestTask(
            instruction="测试政务门户的可用性",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test-model",
        )
        blocked = PageDiscoveryResult(
            success=False,
            summary="登录受阻",
            login_status="blocked",
            blocked_reason="需要人工输入动态验证码。",
        )
        with (
            patch("agent.orchestrator._load_runtime_config", return_value=(task, "openai", "test-model")),
            patch("agent.orchestrator._load_architect_model_config", return_value=("openai", "test-model", False)),
            patch("agent.mcp_client.playwright_mcp_session", side_effect=fake_session),
            patch("agent.architect_discovery.discover_page_facts", new=AsyncMock(return_value=blocked)),
        ):
            result = await run_architect_agent(
                instruction=task.instruction,
                initial_url=task.initial_url,
                llm_provider="openai",
                llm_model="test-model",
                isolated_context=True,
                browser_discovery_required=True,
                runtime_credentials={"TEST_USERNAME": "user", "TEST_PASSWORD": "secret"},
            )

        self.assertFalse(result.success)
        self.assertIs(observed["headless"], False)
        self.assertEqual(["TEST_PASSWORD", "TEST_USERNAME"], observed["secret_names"])
        self.assertEqual("", observed["storage_state"])
        self.assertEqual("", observed["init_page"])
        self.assertEqual([], observed["process_env_keys"])
        self.assertIsNone(observed["landing_url"])

    def test_task_scoped_secret_file_is_filtered_and_deleted(self) -> None:
        with _temporary_playwright_secrets_file(
            {
                "TEST_USERNAME": "platform-user",
                "TEST_PASSWORD": "platform-secret",
                "OPENAI_API_KEY": "must-not-be-written",
            }
        ) as secrets_path:
            path = Path(secrets_path)
            self.assertTrue(path.exists())
            content = path.read_text(encoding="utf-8")
            self.assertIn("TEST_USERNAME", content)
            self.assertIn("platform-secret", content)
            self.assertNotIn("OPENAI_API_KEY", content)
        self.assertFalse(path.exists())

    def test_one_character_captcha_is_not_registered_as_a_global_mcp_redaction_secret(self) -> None:
        with _temporary_playwright_secrets_file(
            {"TEST_USERNAME": "platform-user", "TEST_PASSWORD": "platform-secret", "TEST_CAPTCHA": "1"}
        ) as secrets_path:
            content = Path(secrets_path).read_text(encoding="utf-8")

        self.assertIn("TEST_USERNAME", content)
        self.assertNotIn("TEST_CAPTCHA", content)

    def test_mcp_config_uses_secret_file_without_embedding_values(self) -> None:
        with patch("agent.mcp_client.resolve_npx_command", return_value="npx.cmd"):
            config = build_playwright_mcp_config(
                headless=True,
                secrets_path="C:/temp/task.env",
                storage_state="C:/temp/auto-login.json",
                init_page="C:/repo/agent/case_split_init_page.cjs",
                process_env={"TEST_USERNAME": "task-user"},
            )
        args = config["playwright"]["args"]
        self.assertIn("--secrets", args)
        self.assertIn("C:/temp/task.env", args)
        self.assertIn("--storage-state", args)
        self.assertIn("C:/temp/auto-login.json", args)
        self.assertIn("--init-page", args)
        self.assertIn("C:/repo/agent/case_split_init_page.cjs", args)
        self.assertEqual("task-user", config["playwright"]["env"]["TEST_USERNAME"])
        self.assertNotIn("platform-secret", args)

    async def test_discovery_prompt_contains_only_secret_identifiers_and_keeps_same_origin_pages(self) -> None:
        graph = _FakeGraph(
            {
                "success": True,
                "summary": "已完成探索",
                "login_status": "authenticated",
                "pages": [
                    {
                        "url": "https://example.test/portal",
                        "title": "政务门户",
                        "visible_texts": ["办事服务"],
                        "controls": ["办事服务"],
                        "evidence": ["link 办事服务"],
                    },
                    {
                        "url": "https://external.test/ignored",
                        "title": "外部页面",
                        "evidence": ["external"],
                    },
                ],
                "observed_capabilities": ["可进入办事服务"],
                "blocked_reason": "",
            }
        )
        mcp = type("MCP", (), {"tools": [], "connected": True, "tool_names": []})()
        with (
            patch(
                "agent.architect_discovery.run_browser_preflight",
                new=AsyncMock(
                    return_value=BrowserPreflightResult(
                        snapshot_text="https://example.test/portal 政务门户 办事服务 link 办事服务"
                    )
                ),
            ),
            patch("agent.architect_discovery._build_graph", return_value=graph),
        ):
            result = await discover_page_facts(
                instruction="测试政务门户的可用性",
                initial_url="https://example.test/login",
                mcp=mcp,
                provider_id="openai",
                model_name="test-model",
                auth_strategy="password_login",
                secret_names=["TEST_USERNAME", "TEST_PASSWORD"],
            )

        self.assertTrue(result.success)
        self.assertEqual(["https://example.test/portal"], [page.url for page in result.pages])
        prompt = graph.initial_state["messages"][1].content
        self.assertIn("TEST_USERNAME", prompt)
        self.assertIn("TEST_PASSWORD", prompt)
        self.assertNotIn("platform-secret", prompt)

    async def test_password_login_is_completed_deterministically_before_model_exploration(self) -> None:
        graph = _FakeGraph(
            {
                "success": True,
                "summary": "已完成探索",
                "login_status": "authenticated",
                "pages": [
                    {
                        "url": "https://example.test/portal",
                        "title": "政务门户",
                        "controls": ["办事服务"],
                        "evidence": ["link 办事服务"],
                    }
                ],
                "observed_capabilities": [],
                "blocked_reason": "",
            }
        )
        setup = PlannerSetupResult(
            executed=True,
            login_required=True,
            login_submitted=True,
            post_setup_still_login=False,
            snapshot_text="https://example.test/portal 政务门户 link 办事服务",
        )
        mcp = type("MCP", (), {"tools": [], "connected": True, "tool_names": []})()
        execute_login = AsyncMock(return_value=setup)
        with (
            patch.dict(
                os.environ,
                {
                    "TEST_USERNAME": "platform-user",
                    "TEST_PASSWORD": "platform-secret",
                    "TEST_CAPTCHA": "fixed-code",
                },
                clear=False,
            ),
            patch(
                "agent.architect_discovery.run_browser_preflight",
                new=AsyncMock(
                    return_value=BrowserPreflightResult(
                        snapshot_text="用户名 密码 验证码 登录"
                    )
                ),
            ),
            patch("agent.architect_discovery.execute_planner_setup_action_dsl", new=execute_login),
            patch("agent.architect_discovery._build_graph", return_value=graph),
        ):
            result = await discover_page_facts(
                instruction="测试政务门户的可用性",
                initial_url="https://example.test/login",
                mcp=mcp,
                provider_id="openai",
                model_name="test-model",
                auth_strategy="password_login",
                secret_names=["TEST_USERNAME", "TEST_PASSWORD", "TEST_CAPTCHA"],
            )

        self.assertTrue(result.success)
        execute_login.assert_awaited_once()
        prompt = graph.initial_state["messages"][1].content
        self.assertNotIn("platform-user", prompt)
        self.assertNotIn("platform-secret", prompt)
        self.assertNotIn("fixed-code", prompt)

    async def test_blocked_login_returns_no_page_facts(self) -> None:
        graph = _FakeGraph(
            {
                "success": False,
                "summary": "需要动态验证码",
                "login_status": "blocked",
                "pages": [],
                "observed_capabilities": [],
                "blocked_reason": "登录需要人工输入动态验证码。",
            }
        )
        mcp = type("MCP", (), {"tools": [], "connected": True, "tool_names": []})()
        with (
            patch(
                "agent.architect_discovery.run_browser_preflight",
                new=AsyncMock(return_value=BrowserPreflightResult(snapshot_text="动态验证码")),
            ),
            patch("agent.architect_discovery._build_graph", return_value=graph),
        ):
            result = await discover_page_facts(
                instruction="测试门户",
                initial_url="https://example.test/login",
                mcp=mcp,
                provider_id="openai",
                model_name="test-model",
                auth_strategy="password_login",
            )
        self.assertFalse(result.success)
        self.assertIn("动态验证码", result.blocked_reason)

    async def test_truncated_discovery_json_is_repaired_from_existing_browser_evidence(self) -> None:
        graph = _FakeGraph('{"success":true,"login_status":"authenticated","pages":[{')
        repair_model = _FakeModel(
            {
                "success": True,
                "summary": "已整理页面事实",
                "login_status": "authenticated",
                "pages": [
                    {
                        "url": "https://example.test/home",
                        "title": "政务门户首页",
                        "controls": ["办事服务"],
                        "evidence": ["link 办事服务"],
                    }
                ],
                "observed_capabilities": [],
                "blocked_reason": "",
            }
        )
        mcp = type("MCP", (), {"tools": [], "connected": True, "tool_names": []})()
        with (
            patch(
                "agent.architect_discovery.run_browser_preflight",
                new=AsyncMock(
                    return_value=BrowserPreflightResult(
                        snapshot_text="https://example.test/home 政务门户首页 link 办事服务"
                    )
                ),
            ),
            patch("agent.architect_discovery._build_graph", return_value=graph),
            patch("agent.architect_discovery._create_model", return_value=repair_model),
        ):
            result = await discover_page_facts(
                instruction="测试政务门户的可用性",
                initial_url="https://example.test/login",
                mcp=mcp,
                provider_id="openai",
                model_name="test-model",
                auth_strategy="none",
            )

        self.assertTrue(result.success)
        self.assertEqual("政务门户首页", result.pages[0].title)
        self.assertTrue(any("JSON 被截断" in step for step in result.steps))

    def test_split_prompt_forbids_features_missing_from_page_facts(self) -> None:
        task = TestTask(
            instruction="测试政务门户的可用性",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        prompt = _build_architect_message(
            task,
            isolated_context=True,
            page_facts='{"observed_capabilities":["办事服务"]}',
        )
        self.assertIn("draft only cases and route fragments supported by the page facts", prompt)
        self.assertIn("Do not infer common website features", prompt)

    def test_split_output_requires_exact_browser_evidence_for_every_case(self) -> None:
        task = TestTask(
            instruction="测试政务门户的可用性",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        output = json.dumps(
            {
                "summary": "拆分完成",
                "drafts": [
                    {
                        "title": "全局搜索可用性",
                        "instruction": "使用全局搜索。",
                        "success_criteria": ["搜索结果可见"],
                        "page_evidence": ["全局搜索"],
                    }
                ],
            },
            ensure_ascii=False,
        )
        facts = json.dumps({"pages": [{"controls": ["办事服务"]}]}, ensure_ascii=False)
        with self.assertRaisesRegex(ValueError, "page_evidence was not found"):
            _parse_architect_payload(output, task, page_facts=facts)

        supported_output = output.replace("全局搜索", "办事服务")
        _, _, drafts = _parse_architect_payload(supported_output, task, page_facts=facts)
        self.assertEqual(["办事服务"], drafts[0].page_evidence)


if __name__ == "__main__":
    unittest.main()
