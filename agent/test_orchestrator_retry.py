from __future__ import annotations

import os
from contextlib import asynccontextmanager
import unittest
from unittest.mock import AsyncMock, patch

from agent.orchestrator import (
    _is_model_failover_error,
    _is_transient_agent_error,
    _load_model_failover_configs,
    _wait_before_agent_retry,
    is_model_provider_failure_text,
    run_architect_agent,
    run_generator_agent,
    run_healer_agent,
    run_planner_agent,
)
from agent.schemas import GeneratedTestResult, HealerRunResult, PlannerRunResult, TestArchitectResult, TestTask


class OrchestratorRetryTests(unittest.IsolatedAsyncioTestCase):
    def test_blank_failover_chain_discovers_other_complete_provider_config(self) -> None:
        def validate(provider_id: str, _model_name: str) -> None:
            if provider_id not in {"qwen", "openai_http"}:
                raise RuntimeError("provider is not configured")

        with (
            patch.dict(
                os.environ,
                {
                    "AGENT_LLM_FAILOVER_PROVIDERS": "",
                    "PLANNER_LLM_FAILOVER_PROVIDERS": "",
                    "AGENT_LLM_AUTO_FAILOVER": "true",
                    "ARCHITECT_LLM_PROVIDER": "openai_http",
                },
                clear=False,
            ),
            patch("agent.graph._validate_model_config", side_effect=validate),
        ):
            configs, notes = _load_model_failover_configs(
                "qwen",
                "qwen-primary",
                stage="planner",
            )

        self.assertEqual("qwen", configs[0][0])
        self.assertEqual("openai_http", configs[1][0])
        self.assertTrue(any("automatically discovered" in note for note in notes))

    def test_transient_error_detection_ignores_non_retryable_validation_errors(self) -> None:
        self.assertTrue(_is_transient_agent_error(RuntimeError("HTTP status 500: unexpected EOF")))
        self.assertTrue(_is_transient_agent_error(RuntimeError("connection reset by peer")))
        self.assertTrue(_is_transient_agent_error(RuntimeError("Could not connect to OpenAI-compatible HTTP API")))
        self.assertFalse(_is_transient_agent_error(ValueError("Action DSL is not valid JSON")))
        self.assertTrue(_is_model_failover_error(RuntimeError("status 403: free quota exhausted")))
        self.assertFalse(_is_model_failover_error(ValueError("Action DSL is not valid JSON")))
        self.assertTrue(is_model_provider_failure_text("API key is invalid, lacks permission, or the model is not authorized"))
        self.assertFalse(is_model_provider_failure_text("Action DSL validation failed: browser_navigate is unsupported"))

    async def test_retry_backoff_uses_async_sleep(self) -> None:
        with patch("agent.orchestrator.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await _wait_before_agent_retry(2)

        sleep.assert_awaited_once_with(1.5)

    async def test_generator_retries_transient_model_error_without_user_intervention(self) -> None:
        calls = 0

        async def fake_generate(**_kwargs: object) -> GeneratedTestResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("OpenAI-compatible API returned status 500: unexpected EOF")
            return GeneratedTestResult(success=True, summary="Recovered after retry.")

        with (
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="test"), "openai", "test"),
            ),
            patch("agent.orchestrator.generate_playwright_test", side_effect=fake_generate),
            patch("agent.orchestrator._wait_before_agent_retry", return_value=None),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_generator_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
                approved_plan="# Plan",
            )

        self.assertTrue(result.success)
        self.assertEqual(2, calls)
        self.assertIn("transient model failure", "\n".join(result.steps))

    async def test_architect_retries_transient_connection_error_without_dropping_suite_stage(self) -> None:
        calls = 0

        async def fake_draft(**_kwargs: object) -> TestArchitectResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Could not connect to OpenAI-compatible HTTP API")
            return TestArchitectResult(success=True, summary="Recovered suite split.")

        with (
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="test"), "openai", "test"),
            ),
            patch("agent.orchestrator.draft_test_cases", side_effect=fake_draft),
            patch("agent.orchestrator._wait_before_agent_retry", return_value=None),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_architect_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="test",
            )

        self.assertTrue(result.success)
        self.assertEqual(2, calls)
        self.assertIn("transient model failure", "\n".join(result.steps))

    async def test_generator_switches_to_configured_provider_after_quota_failure(self) -> None:
        calls: list[tuple[str, str]] = []

        async def fake_generate(**kwargs: object) -> GeneratedTestResult:
            provider_id = str(kwargs["provider_id"])
            model_name = str(kwargs["model_name"])
            calls.append((provider_id, model_name))
            if provider_id == "openai":
                raise RuntimeError("OpenAI API returned status 403: free quota exhausted")
            return GeneratedTestResult(success=True, summary="Recovered through provider failover.")

        with (
            patch.dict(os.environ, {"AGENT_LLM_FAILOVER_PROVIDERS": "gemini=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="primary"), "openai", "primary"),
            ),
            patch("agent.orchestrator.generate_playwright_test", side_effect=fake_generate),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_generator_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="primary",
                approved_plan="# Plan",
            )

        self.assertTrue(result.success)
        self.assertEqual([("openai", "primary"), ("gemini", "fallback-model")], calls)
        self.assertIn("failover succeeded with gemini/fallback-model", "\n".join(result.steps))

    async def test_generator_failover_handles_returned_model_failure_object(self) -> None:
        calls: list[str] = []

        async def fake_generate(**kwargs: object) -> GeneratedTestResult:
            provider_id = str(kwargs["provider_id"])
            calls.append(provider_id)
            if provider_id == "qwen":
                return GeneratedTestResult(
                    success=False,
                    error="Alibaba Qwen API key is invalid, lacks permission, or the model is not authorized.",
                )
            return GeneratedTestResult(success=True, summary="Recovered without restarting Generator stage.")

        with (
            patch.dict(os.environ, {"GENERATOR_LLM_FAILOVER_PROVIDERS": "openai=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="qwen", llm_model="primary"), "qwen", "primary"),
            ),
            patch("agent.orchestrator.generate_playwright_test", side_effect=fake_generate),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_generator_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="qwen",
                llm_model="primary",
                approved_plan="# Plan",
            )

        self.assertTrue(result.success)
        self.assertEqual(["qwen", "openai"], calls)
        self.assertIn("failover succeeded with openai/fallback-model", "\n".join(result.steps))

    async def test_generator_does_not_fail_over_for_deterministic_content_error(self) -> None:
        calls: list[str] = []

        async def fake_generate(**kwargs: object) -> GeneratedTestResult:
            calls.append(str(kwargs["provider_id"]))
            raise ValueError("Action DSL is not valid JSON")

        with (
            patch.dict(os.environ, {"AGENT_LLM_FAILOVER_PROVIDERS": "gemini=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="primary"), "openai", "primary"),
            ),
            patch("agent.orchestrator.generate_playwright_test", side_effect=fake_generate),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_generator_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="primary",
                approved_plan="# Plan",
            )

        self.assertFalse(result.success)
        self.assertEqual(["openai"], calls)

    async def test_planner_keeps_browser_session_and_switches_model_provider(self) -> None:
        calls: list[str] = []
        session_marker = object()

        @asynccontextmanager
        async def fake_session(**_kwargs: object):
            yield session_marker

        async def fake_plan(**kwargs: object) -> PlannerRunResult:
            self.assertIs(session_marker, kwargs["mcp"])
            provider_id = str(kwargs["provider_id"])
            calls.append(provider_id)
            if provider_id == "openai":
                raise RuntimeError("status 503: model temporarily unavailable")
            return PlannerRunResult(success=True, summary="Planner recovered.")

        with (
            patch.dict(os.environ, {"PLANNER_LLM_FAILOVER_PROVIDERS": "gemini=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="primary"), "openai", "primary"),
            ),
            patch("agent.orchestrator.playwright_mcp_session", side_effect=fake_session),
            patch("agent.orchestrator.plan_from_site", side_effect=fake_plan),
            patch("agent.orchestrator._wait_before_agent_retry", return_value=None),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_planner_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="primary",
            )

        self.assertTrue(result.success)
        self.assertEqual(["openai", "openai", "openai", "gemini"], calls)
        self.assertIn("failover succeeded with gemini/fallback-model", "\n".join(result.steps))

    async def test_architect_switches_to_stage_specific_failover_provider(self) -> None:
        calls: list[str] = []

        async def fake_draft(**kwargs: object) -> TestArchitectResult:
            provider_id = str(kwargs["provider_id"])
            calls.append(provider_id)
            if provider_id == "openai":
                raise RuntimeError("status 403: insufficient_quota")
            return TestArchitectResult(success=True, summary="Architect recovered.")

        with (
            patch.dict(os.environ, {"ARCHITECT_LLM_FAILOVER_PROVIDERS": "gemini=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="primary"), "openai", "primary"),
            ),
            patch("agent.orchestrator._load_architect_model_config", return_value=("openai", "primary", False)),
            patch("agent.orchestrator.draft_test_cases", side_effect=fake_draft),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_architect_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="primary",
            )

        self.assertTrue(result.success)
        self.assertEqual(["openai", "gemini"], calls)

    async def test_healer_switches_to_stage_specific_failover_provider(self) -> None:
        calls: list[str] = []

        async def fake_heal(**kwargs: object) -> HealerRunResult:
            provider_id = str(kwargs["provider_id"])
            calls.append(provider_id)
            if provider_id == "openai":
                raise RuntimeError("status 404: model not found")
            return HealerRunResult(success=True, summary="Healer recovered.")

        with (
            patch.dict(os.environ, {"HEALER_LLM_FAILOVER_PROVIDERS": "gemini=fallback-model"}),
            patch(
                "agent.orchestrator._load_runtime_config",
                return_value=(TestTask(instruction="test", initial_url="https://example.test", llm_provider="openai", llm_model="primary"), "openai", "primary"),
            ),
            patch("agent.orchestrator._load_healer_model_config", return_value=("openai", "primary", False)),
            patch("agent.orchestrator.heal_generated_test", side_effect=fake_heal),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            result = await run_healer_agent(
                instruction="test",
                initial_url="https://example.test",
                llm_provider="openai",
                llm_model="primary",
                approved_plan="# Plan",
                generated_code="test('x', async () => {})",
                failure_context="runner failed",
            )

        self.assertTrue(result.success)
        self.assertEqual(["openai", "gemini"], calls)
