"""Deterministic API planning strategy based on parsed OpenAPI operations."""

from __future__ import annotations

from typing import Any

from .api_document_parser import parse_api_document
from .api_models import ApiOperation, ApiPlanResult, ApiTestScenario


def _example_for_schema(schema: dict[str, Any], *, boundary: bool = False) -> Any:
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    schema_type = schema.get("type")
    if schema_type == "object" or isinstance(schema.get("properties"), dict):
        required = set(schema.get("required") or [])
        return {
            name: _example_for_schema(value if isinstance(value, dict) else {}, boundary=boundary)
            for name, value in (schema.get("properties") or {}).items()
            if name in required or not boundary
        }
    if schema_type == "array":
        item = _example_for_schema(
            schema.get("items") if isinstance(schema.get("items"), dict) else {},
            boundary=boundary,
        )
        count = int(schema.get("minItems") or 1)
        return [item] * max(1, min(count, 3))
    if schema_type in {"integer", "number"}:
        if boundary and schema.get("maximum") is not None:
            return schema["maximum"]
        if schema.get("minimum") is not None:
            return schema["minimum"]
        return 1
    if schema_type == "boolean":
        return True
    if boundary and schema.get("maxLength") is not None:
        return "x" * min(int(schema["maxLength"]), 128)
    if schema.get("minLength") is not None:
        return "x" * max(1, min(int(schema["minLength"]), 32))
    if schema.get("format") == "uuid":
        return "00000000-0000-4000-8000-000000000001"
    if schema.get("format") in {"date", "date-time"}:
        return "2026-01-01" if schema.get("format") == "date" else "2026-01-01T00:00:00Z"
    return "test"


def _success_statuses(operation: ApiOperation) -> list[int]:
    statuses = sorted(
        int(status)
        for status in operation.response_schemas
        if str(status).isdigit() and 200 <= int(status) < 300
    )
    return statuses or [200, 201, 202, 204]


def _response_schema(operation: ApiOperation, statuses: list[int]) -> dict[str, Any]:
    for status in statuses:
        value = operation.response_schemas.get(str(status))
        if isinstance(value, dict):
            return value
    for key, value in operation.response_schemas.items():
        if key.startswith("2") and isinstance(value, dict):
            return value
    return {}


def _request_values(operation: ApiOperation, *, boundary: bool = False) -> tuple[str, dict[str, Any], dict[str, str]]:
    path = operation.path
    query: dict[str, Any] = {}
    headers: dict[str, str] = {}
    for parameter in operation.parameters:
        value = parameter.example
        if value is None:
            value = _example_for_schema(parameter.schema_definition, boundary=boundary)
        if parameter.location == "path":
            path = path.replace("{" + parameter.name + "}", str(value))
        elif parameter.location == "query" and (parameter.required or not boundary):
            query[parameter.name] = value
        elif parameter.location == "header" and parameter.required:
            headers[parameter.name] = str(value)
    return path, query, headers


def _selected_operations(operations: list[ApiOperation], instruction: str) -> list[ApiOperation]:
    text = instruction.strip().lower()
    if not text:
        return operations
    matches = [
        operation
        for operation in operations
        if operation.operation_id.lower() in text
        or operation.path.lower() in text
        or f"{operation.method.lower()} {operation.path.lower()}" in text
    ]
    return matches or operations


def plan_api_tests(
    *,
    document: dict[str, Any] | str,
    instruction: str = "",
    operation_ids: list[str] | None = None,
    max_scenarios: int = 50,
) -> ApiPlanResult:
    parsed = parse_api_document(document, operation_ids=operation_ids)
    if not parsed.success:
        return ApiPlanResult(success=False, error=parsed.error, warnings=parsed.warnings)

    scenarios: list[ApiTestScenario] = []
    for operation in _selected_operations(parsed.operations, instruction):
        path, query, headers = _request_values(operation)
        positive_statuses = _success_statuses(operation)
        positive_body = (
            _example_for_schema(operation.request_body_schema)
            if operation.request_body_schema
            else None
        )
        scenarios.append(
            ApiTestScenario(
                scenario_id=f"{operation.operation_id}_positive",
                title=f"{operation.method} {operation.path} positive",
                category="positive",
                operation_id=operation.operation_id,
                method=operation.method,
                path=path,
                query=query,
                headers=headers,
                body=positive_body,
                expected_statuses=positive_statuses,
                response_schema=_response_schema(operation, positive_statuses),
                notes=["Valid request using documented required fields and examples."],
            )
        )

        required_parameters = [item for item in operation.parameters if item.required]
        if required_parameters or operation.request_body_required:
            missing = required_parameters[0] if required_parameters else None
            negative_path, negative_query, negative_headers = _request_values(operation)
            if missing:
                if missing.location == "path":
                    negative_path = (
                        operation.path.replace("{" + missing.name + "}", "")
                        .replace("//", "/")
                        .rstrip("/")
                        or "/"
                    )
                elif missing.location == "query":
                    negative_query.pop(missing.name, None)
                elif missing.location == "header":
                    negative_headers.pop(missing.name, None)
            scenarios.append(
                ApiTestScenario(
                    scenario_id=f"{operation.operation_id}_missing_required",
                    title=f"{operation.method} {operation.path} missing required input",
                    category="negative",
                    operation_id=operation.operation_id,
                    method=operation.method,
                    path=negative_path,
                    query=negative_query,
                    headers=negative_headers,
                    body=None if operation.request_body_required else positive_body,
                    expected_statuses=[400, 401, 404, 422],
                    notes=["Omit one required parameter or the required request body."],
                )
            )

        boundary_path, boundary_query, boundary_headers = _request_values(operation, boundary=True)
        boundary_body = (
            _example_for_schema(operation.request_body_schema, boundary=True)
            if operation.request_body_schema
            else None
        )
        if operation.parameters or operation.request_body_schema:
            scenarios.append(
                ApiTestScenario(
                    scenario_id=f"{operation.operation_id}_boundary",
                    title=f"{operation.method} {operation.path} boundary",
                    category="boundary",
                    operation_id=operation.operation_id,
                    method=operation.method,
                    path=boundary_path,
                    query=boundary_query,
                    headers=boundary_headers,
                    body=boundary_body,
                    expected_statuses=sorted(set([*positive_statuses, 400, 422])),
                    response_schema={},
                    notes=["Exercise documented minimum/maximum length, value, or collection bounds."],
                )
            )

        if operation.security:
            scenarios.append(
                ApiTestScenario(
                    scenario_id=f"{operation.operation_id}_unauthorized",
                    title=f"{operation.method} {operation.path} without authorization",
                    category="auth",
                    operation_id=operation.operation_id,
                    method=operation.method,
                    path=path,
                    query=query,
                    body=positive_body,
                    expected_statuses=[401, 403],
                    notes=["Do not merge platform-managed authorization headers for this scenario."],
                )
            )

        if len(scenarios) >= max(1, max_scenarios):
            break

    scenarios = scenarios[: max(1, max_scenarios)]
    if not scenarios:
        return ApiPlanResult(success=False, error="API Planner produced no scenarios.")
    categories = sorted({item.category for item in scenarios})
    return ApiPlanResult(
        success=True,
        summary=(
            f"API Planner generated {len(scenarios)} scenarios for "
            f"{len({item.operation_id for item in scenarios})} operation(s): {', '.join(categories)}."
        ),
        scenarios=scenarios,
        warnings=parsed.warnings,
    )
