from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.case_definition_conflict import (
    CaseDefinitionConflictCheck,
    CaseDefinitionValidationError,
    authoritative_case_definition_text,
    detect_case_definition_conflicts,
    format_case_definition_conflicts,
    prioritize_case_definition_instruction,
)


class StaticModel:
    def __init__(self, content: str) -> None:
        self.content = content
        self.messages = []

    async def ainvoke(self, messages):  # noqa: ANN001 - LangChain-compatible test double.
        self.messages = messages
        return SimpleNamespace(content=self.content)


class SequenceModel:
    def __init__(self, *contents: str) -> None:
        self.contents = list(contents)
        self.calls = 0

    async def ainvoke(self, messages):  # noqa: ANN001 - LangChain-compatible test double.
        index = min(self.calls, len(self.contents) - 1)
        self.calls += 1
        return SimpleNamespace(content=self.contents[index])


class CaseDefinitionConflictTests(unittest.TestCase):
    def test_directly_conflicting_description_and_step_are_returned_in_chinese(self) -> None:
        model = StaticModel(
            '{"has_conflict":true,"summary":"最终门户目标不一致",'
            '"conflicts":[{"left":"名称","right":"步骤 2","reason":"名称要求进入政务门户，但步骤要求进入运营门户，且没有过渡条件"}]}'
        )
        check = asyncio.run(
            detect_case_definition_conflicts(
                instruction=(
                    "名称：登录并且进入政务门户。\n"
                    "步骤 1：登录。\n预期 1：门户选择出现。\n"
                    "步骤 2：点击运营门户。\n预期 2：进入运营门户页面。"
                ),
                llm_provider=None,
                llm_model=None,
                model=model,
            )
        )

        self.assertTrue(check.has_conflict)
        self.assertEqual("名称", check.conflicts[0].left)
        self.assertIn("步骤 2", format_case_definition_conflicts(check))
        self.assertIn("最终门户目标不一致", format_case_definition_conflicts(check))
        self.assertIn("用例名称和描述是次要探索背景", model.messages[0].content)

    def test_consistent_precondition_and_follow_up_step_can_continue(self) -> None:
        check = asyncio.run(
            detect_case_definition_conflicts(
                instruction="前置条件：已登录。\n步骤：进入订单页并搜索订单。\n预期：显示匹配订单。",
                llm_provider=None,
                llm_model=None,
                model=StaticModel('{"has_conflict":false,"summary":"","conflicts":[]}'),
            )
        )

        self.assertFalse(check.has_conflict)
        self.assertEqual([], check.conflicts)

    def test_confirmed_conflict_prioritizes_steps_and_expected_results(self) -> None:
        instruction = (
            "请为以下平台用例生成测试代码。\n\n"
            "## 用例信息\n"
            "名称：登录并进入政务门户\n"
            "描述：\n"
            "登录后应进入政务门户。\n\n"
            "## 前置条件\n"
            "用户可以打开登录页。\n\n"
            "## 步骤与预期\n"
            "1. 步骤：登录系统\n"
            "   预期：登录成功。\n"
            "2. 步骤：点击运营门户\n"
            "   预期：进入运营门户页面。\n\n"
            "## 生成约束\n"
            "从平台环境的初始 URL 开始。"
        )
        conflict = CaseDefinitionConflictCheck(
            has_conflict=True,
            summary="描述与最终步骤目标不一致",
            conflicts=[
                {
                    "left": "描述",
                    "right": "步骤 2/预期 2",
                    "reason": "描述要求政务门户，步骤要求运营门户",
                }
            ],
        )

        resolved = prioritize_case_definition_instruction(instruction, conflict)

        self.assertIn("<case_definition_execution_policy=steps_and_expected_over_description>", resolved)
        self.assertLess(resolved.index("点击运营门户"), resolved.index("原始描述"))
        self.assertIn("进入运营门户页面", resolved)
        self.assertIn("登录后应进入政务门户", resolved)
        self.assertNotIn("政务门户", authoritative_case_definition_text(resolved))
        self.assertIn("运营门户", authoritative_case_definition_text(resolved))

    def test_consistent_definition_keeps_original_instruction_for_combined_exploration(self) -> None:
        instruction = "描述：打开订单页\n步骤：搜索订单\n预期：显示订单"
        check = CaseDefinitionConflictCheck(has_conflict=False)

        self.assertIs(
            instruction,
            prioritize_case_definition_instruction(instruction, check),
        )

    def test_conflict_without_a_locatable_reason_is_rejected(self) -> None:
        with self.assertRaises(CaseDefinitionValidationError):
            asyncio.run(
                detect_case_definition_conflicts(
                    instruction="任意用例",
                    llm_provider=None,
                    llm_model=None,
                    model=StaticModel('{"has_conflict":true,"summary":"有冲突","conflicts":[]}'),
                )
            )

    def test_single_false_conflict_is_rejected_by_independent_confirmation(self) -> None:
        model = SequenceModel(
            '{"has_conflict":true,"summary":"误判","conflicts":['
            '{"left":"描述","right":"步骤 1","reason":"误将先后关系视为冲突"}]}',
            '{"has_conflict":false,"summary":"","conflicts":[]}',
        )

        check = asyncio.run(
            detect_case_definition_conflicts(
                instruction="前置条件：登录。步骤 1：登录后进入订单页。",
                llm_provider=None,
                llm_model=None,
                model=model,
            )
        )

        self.assertFalse(check.has_conflict)
        self.assertEqual(2, model.calls)

    def test_invalid_first_output_is_repaired_internally(self) -> None:
        model = SequenceModel(
            "not-json",
            '{"has_conflict":false,"summary":"","conflicts":[]}',
        )

        check = asyncio.run(
            detect_case_definition_conflicts(
                instruction="步骤：打开订单页。预期：订单页可见。",
                llm_provider=None,
                llm_model=None,
                model=model,
            )
        )

        self.assertFalse(check.has_conflict)
        self.assertEqual(2, model.calls)

    def test_model_invocation_failure_uses_stage_provider_failover(self) -> None:
        calls: list[tuple[str, str]] = []

        class FailingModel:
            async def ainvoke(self, _messages):
                raise RuntimeError("status 403: API key is invalid or model is not authorized")

        def create_model(provider: str, model: str):
            calls.append((provider, model))
            if provider == "qwen":
                return FailingModel()
            return StaticModel('{"has_conflict":false,"summary":"","conflicts":[]}')

        with (
            patch.dict(
                os.environ,
                {"CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS": "openai=fallback-model"},
            ),
            patch("agent.graph._create_model", side_effect=create_model),
            patch("agent.graph._validate_model_config", return_value=None),
        ):
            check = asyncio.run(
                detect_case_definition_conflicts(
                    instruction="A consistent case.",
                    llm_provider="qwen",
                    llm_model="primary",
                )
            )

        self.assertFalse(check.has_conflict)
        self.assertEqual([("qwen", "primary"), ("openai", "fallback-model")], calls)
