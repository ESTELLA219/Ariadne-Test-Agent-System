"""Resolve a natural-language test request to a platform project and scenario."""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from .platform_mcp import PlatformGateway


class PlatformTarget(BaseModel):
    project_id: str
    project_name: str
    product_line_id: str
    product_line_name: str
    scenario_id: str
    scenario_name: str
    reason: str = ""


def _message_text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text") or "") if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content or "")


def _json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
    candidate = fenced.group(1) if fenced else stripped
    if not candidate.startswith("{"):
        match = re.search(r"\{.*\}", candidate, re.DOTALL)
        candidate = match.group(0) if match else candidate
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise RuntimeError("Platform target resolver returned a non-object result.")
    return parsed


def _target(candidate: dict[str, str], *, reason: str = "") -> PlatformTarget:
    return PlatformTarget(
        project_id=candidate["project_id"],
        project_name=candidate["project_name"],
        product_line_id=candidate["product_line_id"],
        product_line_name=candidate["product_line_name"],
        scenario_id=candidate["scenario_id"],
        scenario_name=candidate["scenario_name"],
        reason=reason,
    )


async def resolve_platform_target(
    *,
    gateway: PlatformGateway,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    model: Any | None = None,
) -> PlatformTarget:
    projects_payload = await gateway.list_projects()
    projects = projects_payload.get("projects") or []
    candidates: list[dict[str, str]] = []

    for project in projects:
        project_id = str(project.get("id") or "").strip()
        if not project_id:
            continue
        structure = await gateway.get_project_structure(project_id=project_id)
        project_data = structure.get("project") or project
        for line in structure.get("productLines") or []:
            for scenario in line.get("scenarios") or []:
                scenario_id = str(scenario.get("id") or "").strip()
                if not scenario_id:
                    continue
                candidates.append(
                    {
                        "project_id": project_id,
                        "project_name": str(project_data.get("name") or project.get("name") or ""),
                        "project_description": str(
                            project_data.get("description") or project.get("description") or ""
                        ),
                        "product_line_id": str(line.get("id") or ""),
                        "product_line_name": str(line.get("name") or ""),
                        "product_line_description": str(line.get("description") or ""),
                        "scenario_id": scenario_id,
                        "scenario_name": str(scenario.get("name") or ""),
                        "scenario_description": str(scenario.get("description") or ""),
                    }
                )

    if not candidates:
        raise RuntimeError("自动化测试平台中没有可用于创建 UI 用例的场景。")
    if len(candidates) == 1:
        return _target(candidates[0], reason="平台中只有一个可用场景。")

    if model is None:
        from .graph import _create_model

        model = _create_model(llm_provider, llm_model)

    response = await model.ainvoke(
        [
            SystemMessage(
                content=(
                    "你负责把用户的 UI 自动化测试需求匹配到自动化测试平台中的项目、产品线和场景。"
                    "只能从候选列表选择，不能编造 ID。根据名称和描述做语义匹配。"
                    "如果没有明显匹配或多个候选同样合理，返回 ambiguous=true；否则返回 ambiguous=false。"
                    "只输出 JSON：{\"project_id\":\"...\",\"scenario_id\":\"...\","
                    "\"ambiguous\":false,\"reason\":\"...\"}。"
                )
            ),
            HumanMessage(
                content=(
                    f"目标 URL：{initial_url or ''}\n"
                    f"测试需求：{instruction.strip()}\n"
                    f"平台候选：{json.dumps(candidates, ensure_ascii=False)}"
                )
            ),
        ]
    )
    selected = _json_object(_message_text(response))
    if selected.get("ambiguous") is True:
        labels = "；".join(
            f"{item['project_name']} / {item['product_line_name']} / {item['scenario_name']}"
            for item in candidates[:8]
        )
        raise RuntimeError(f"无法唯一确定平台场景，请在设置中手工选择。候选：{labels}")

    project_id = str(selected.get("project_id") or "").strip()
    scenario_id = str(selected.get("scenario_id") or "").strip()
    match = next(
        (
            item
            for item in candidates
            if item["project_id"] == project_id and item["scenario_id"] == scenario_id
        ),
        None,
    )
    if match is None:
        raise RuntimeError("平台目标解析结果不在候选列表中，已拒绝使用编造的 ID。")
    return _target(match, reason=str(selected.get("reason") or ""))
