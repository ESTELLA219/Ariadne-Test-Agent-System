"""Deterministic Karate DSL generation for structured API plans."""

from __future__ import annotations

import json
import re
from typing import Any

from .api_models import ApiPlanResult, ApiTestScenario, KarateGenerationResult


def _karate_literal(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _single_line(value: str, fallback: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip()
    return cleaned or fallback


def _tag(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")
    return cleaned or fallback


def _fuzzy_marker(schema: dict[str, Any]) -> str:
    schema_type = str(schema.get("type") or "").lower()
    if schema_type == "object" or isinstance(schema.get("properties"), dict):
        return "#object"
    if schema_type == "array":
        return "#array"
    if schema_type in {"integer", "number"}:
        return "#number"
    if schema_type == "boolean":
        return "#boolean"
    if schema_type == "null":
        return "#null"
    if schema_type == "string":
        return "#string"
    return "#present"


def _required_shape(schema: dict[str, Any]) -> Any:
    schema_type = str(schema.get("type") or "").lower()
    properties = schema.get("properties")
    if schema_type == "object" or isinstance(properties, dict):
        required = {str(item) for item in schema.get("required") or []}
        if not isinstance(properties, dict) or not required:
            return None
        return {
            name: _required_shape(child) or _fuzzy_marker(child)
            for name, child in properties.items()
            if name in required and isinstance(child, dict)
        }
    return _fuzzy_marker(schema)


def _schema_assertions(schema: dict[str, Any]) -> list[str]:
    if not schema:
        return []
    schema_type = str(schema.get("type") or "").lower()
    if schema_type == "array":
        lines = ["    And match response == '#array'"]
        items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
        shape = _required_shape(items)
        if isinstance(shape, dict) and shape:
            lines.append(f"    And match each response contains {_karate_literal(shape)}")
        return lines
    if schema_type == "object" or isinstance(schema.get("properties"), dict):
        lines = ["    And match response == '#object'"]
        shape = _required_shape(schema)
        if isinstance(shape, dict) and shape:
            lines.append(f"    And match response contains {_karate_literal(shape)}")
        return lines
    return [f"    And match response == {_karate_literal(_fuzzy_marker(schema))}"]


def _scenario_lines(scenario: ApiTestScenario) -> list[str]:
    title = _single_line(scenario.title, scenario.scenario_id)
    lines = [
        f"  @api @{_tag(scenario.category, 'scenario')} @{_tag(scenario.operation_id, 'operation')}",
        f"  Scenario: {title}",
        f"    # plan-id: {scenario.scenario_id}",
        "    Given url baseUrl",
    ]
    rendered_path = scenario.path.strip().lstrip("/")
    if rendered_path:
        lines.append(f"    And path {_karate_literal(rendered_path)}")

    if scenario.category != "auth":
        if scenario.headers:
            lines.extend(
                [
                    "    * def requestHeaders = karate.merge({}, platformHeaders)",
                    f"    * def requestHeaders = karate.merge(requestHeaders, {_karate_literal(scenario.headers)})",
                    "    And headers requestHeaders",
                ]
            )
        else:
            lines.append("    And headers platformHeaders")
    elif scenario.headers:
        lines.append(f"    And headers {_karate_literal(scenario.headers)}")

    if scenario.query:
        lines.append(f"    And params {_karate_literal(scenario.query)}")
    if scenario.body is not None:
        lines.append(f"    And request {_karate_literal(scenario.body)}")
    lines.append(f"    When method {scenario.method.lower()}")

    statuses = sorted(set(scenario.expected_statuses))
    if len(statuses) == 1:
        lines.append(f"    Then status {statuses[0]}")
    else:
        lines.append(f"    Then match {_karate_literal(statuses)} contains responseStatus")
    lines.extend(_schema_assertions(scenario.response_schema))
    return lines


def validate_karate_feature_source(
    source: str,
    *,
    require_platform_runtime: bool = False,
) -> str | None:
    """Apply a conservative structural check without replacing Karate's parser."""

    if not source.strip():
        return "Karate Generator requires non-empty .feature source."
    if "```" in source:
        return "Karate source must be raw .feature content, not a Markdown fenced block."
    if not re.search(r"(?mi)^\s*Feature:\s*\S", source):
        return "Karate source must declare a Feature."
    if not re.search(r"(?mi)^\s*Scenario(?: Outline)?:\s*\S", source):
        return "Karate source must declare at least one Scenario."
    if require_platform_runtime:
        if not re.search(r"(?mi)^\s*(?:Given|When|And|\*)\s+url\s+baseUrl\b", source):
            return "Generated Karate API source must use the platform-provided baseUrl variable."
        if not re.search(r"(?mi)^\s*(?:When|And|\*)\s+method\s+(?:get|post|put|patch|delete|head|options)\b", source):
            return "Generated Karate API source must execute at least one HTTP method step."
    return None


def generate_karate_test(
    *,
    plan: ApiPlanResult | dict[str, Any],
    suite_name: str = "Karate API tests",
) -> KarateGenerationResult:
    try:
        normalized = plan if isinstance(plan, ApiPlanResult) else ApiPlanResult.model_validate(plan)
        if not normalized.success or not normalized.scenarios:
            raise ValueError(normalized.error or "Karate Generator requires a successful API plan.")

        lines = [f"Feature: {_single_line(suite_name, 'Karate API tests')}", ""]
        for index, scenario in enumerate(normalized.scenarios):
            if index:
                lines.append("")
            lines.extend(_scenario_lines(scenario))
        source = "\n".join(lines).rstrip() + "\n"
        validation_error = validate_karate_feature_source(
            source,
            require_platform_runtime=True,
        )
        if validation_error:
            raise ValueError(validation_error)
        return KarateGenerationResult(
            success=True,
            summary=f"Karate Generator produced one .feature file with {len(normalized.scenarios)} scenario(s).",
            source=source,
            scenario_count=len(normalized.scenarios),
            steps=[
                "Generated platform-native Karate DSL.",
                "Used platform-provided baseUrl and platformHeaders variables.",
                "Kept execution and reporting delegated to the platform Karate Runner.",
            ],
        )
    except Exception as exc:
        return KarateGenerationResult(success=False, error=str(exc))
