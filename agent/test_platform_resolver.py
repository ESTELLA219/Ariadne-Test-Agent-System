from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest

from agent.platform_resolver import resolve_platform_target


class FakeGateway:
    async def list_projects(self):
        return {"projects": [{"id": "project-1", "name": "自动化测试平台"}]}

    async def get_project_structure(self, *, project_id: str):
        self.last_project_id = project_id
        return {
            "project": {"id": project_id, "name": "自动化测试平台"},
            "productLines": [
                {
                    "id": "line-1",
                    "name": "用例管理",
                    "scenarios": [
                        {"id": "scenario-ui", "name": "UI 用例", "description": "UI 自动化"},
                        {"id": "scenario-api", "name": "接口用例", "description": "API 自动化"},
                    ],
                }
            ],
        }


class FakeModel:
    async def ainvoke(self, messages):
        return SimpleNamespace(
            content=(
                '{"project_id":"project-1","scenario_id":"scenario-ui",'
                '"ambiguous":false,"reason":"需求是 UI 自动化"}'
            )
        )


class PlatformResolverTests(unittest.TestCase):
    def test_llm_selects_only_a_candidate_from_platform_structure(self) -> None:
        result = asyncio.run(
            resolve_platform_target(
                gateway=FakeGateway(),
                instruction="为退款页面生成 UI 自动化用例",
                initial_url="http://127.0.0.1:3000",
                llm_provider="openai",
                llm_model="test-model",
                model=FakeModel(),
            )
        )

        self.assertEqual("project-1", result.project_id)
        self.assertEqual("scenario-ui", result.scenario_id)
        self.assertEqual("UI 用例", result.scenario_name)


if __name__ == "__main__":
    unittest.main()
