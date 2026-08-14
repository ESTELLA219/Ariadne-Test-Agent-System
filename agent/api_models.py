"""Schemas for the OpenAPI-to-Karate Agent workflow."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


ApiScenarioCategory = Literal["positive", "negative", "boundary", "auth"]


class ApiParameter(BaseModel):
    name: str
    location: Literal["path", "query", "header", "cookie"] = "query"
    required: bool = False
    description: str = ""
    schema_definition: dict[str, Any] = Field(default_factory=dict)
    example: Any = None


class ApiOperation(BaseModel):
    operation_id: str
    method: str
    path: str
    summary: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    parameters: list[ApiParameter] = Field(default_factory=list)
    request_body_required: bool = False
    request_body_schema: dict[str, Any] = Field(default_factory=dict)
    response_schemas: dict[str, dict[str, Any]] = Field(default_factory=dict)
    security: list[dict[str, list[str]]] = Field(default_factory=list)


class ApiDocumentParseResult(BaseModel):
    success: bool
    title: str = ""
    version: str = ""
    servers: list[str] = Field(default_factory=list)
    operations: list[ApiOperation] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class ApiTestScenario(BaseModel):
    scenario_id: str
    title: str
    category: ApiScenarioCategory
    operation_id: str
    method: str
    path: str
    query: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    expected_statuses: list[int] = Field(default_factory=list)
    response_schema: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ApiPlanResult(BaseModel):
    success: bool
    summary: str = ""
    scenarios: list[ApiTestScenario] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class KarateGenerationResult(BaseModel):
    success: bool
    summary: str = ""
    source: str = ""
    scenario_count: int = 0
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


class ApiFailureAnalysis(BaseModel):
    category: Literal[
        "passed",
        "status_code_mismatch",
        "response_body_mismatch",
        "schema_mismatch",
        "authentication_failure",
        "service_unavailable",
        "request_invalid",
        "source_invalid",
        "unknown",
    ] = "unknown"
    summary: str = ""
    owner: Literal[
        "none",
        "karate_generator",
        "api_contract",
        "api_service",
        "api_environment",
    ] = (
        "karate_generator"
    )
    retryable: bool = False
    evidence: list[str] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
