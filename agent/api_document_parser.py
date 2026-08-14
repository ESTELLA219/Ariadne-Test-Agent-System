"""OpenAPI/Swagger parser for the dedicated API Agent workflow."""

from __future__ import annotations

import json
import re
from typing import Any

from .api_models import ApiDocumentParseResult, ApiOperation, ApiParameter


HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")


def _load_document(document: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(document, dict):
        return document
    raw = str(document or "").strip()
    if not raw:
        raise ValueError("OpenAPI document is empty.")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as json_error:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ValueError(
                "The document is not valid JSON. Install PyYAML to parse OpenAPI YAML documents."
            ) from exc
        try:
            value = yaml.safe_load(raw)
        except Exception as exc:
            raise ValueError(f"OpenAPI YAML could not be parsed: {exc}") from json_error
    if not isinstance(value, dict):
        raise ValueError("OpenAPI document root must be an object.")
    return value


def _resolve_local_ref(document: dict[str, Any], value: Any, *, depth: int = 0) -> Any:
    if depth > 12 or not isinstance(value, dict):
        return value
    ref = value.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return {
            key: _resolve_local_ref(document, item, depth=depth + 1)
            if isinstance(item, dict)
            else [
                _resolve_local_ref(document, entry, depth=depth + 1)
                for entry in item
            ]
            if isinstance(item, list)
            else item
            for key, item in value.items()
        }
    current: Any = document
    for part in ref[2:].split("/"):
        if not isinstance(current, dict):
            return value
        current = current.get(part.replace("~1", "/").replace("~0", "~"))
    if not isinstance(current, dict):
        return value
    merged = {**current, **{key: item for key, item in value.items() if key != "$ref"}}
    return _resolve_local_ref(document, merged, depth=depth + 1)


def _schema_from_content(document: dict[str, Any], content: Any) -> dict[str, Any]:
    if not isinstance(content, dict):
        return {}
    media = content.get("application/json")
    if not isinstance(media, dict):
        media = next((item for item in content.values() if isinstance(item, dict)), {})
    schema = media.get("schema") if isinstance(media, dict) else None
    resolved = _resolve_local_ref(document, schema)
    return resolved if isinstance(resolved, dict) else {}


def _normalize_parameter(document: dict[str, Any], raw: Any) -> ApiParameter | None:
    value = _resolve_local_ref(document, raw)
    if not isinstance(value, dict):
        return None
    name = str(value.get("name") or "").strip()
    location = str(value.get("in") or "query").strip().lower()
    if not name or location not in {"path", "query", "header", "cookie"}:
        return None
    schema = _resolve_local_ref(document, value.get("schema") or {})
    if not isinstance(schema, dict):
        schema = {}
    example = value.get("example", schema.get("example"))
    return ApiParameter(
        name=name,
        location=location,  # type: ignore[arg-type]
        required=bool(value.get("required") or location == "path"),
        description=str(value.get("description") or "").strip(),
        schema_definition=schema,
        example=example,
    )


def _operation_id(method: str, path: str, raw: dict[str, Any]) -> str:
    explicit = str(raw.get("operationId") or raw.get("operation_id") or raw.get("id") or "").strip()
    if explicit:
        return explicit
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", path).strip("_") or "root"
    return f"{method.lower()}_{normalized}"


def _parse_platform_operations(document: dict[str, Any]) -> list[ApiOperation]:
    raw_operations = document.get("operations")
    if not isinstance(raw_operations, list):
        return []
    operations: list[ApiOperation] = []
    for raw in raw_operations:
        if not isinstance(raw, dict):
            continue
        method = str(raw.get("method") or "GET").upper()
        path = str(raw.get("path") or raw.get("pathTemplate") or raw.get("path_template") or "").strip()
        if not path:
            continue
        parameters = [
            item
            for item in (_normalize_parameter(document, value) for value in raw.get("parameters") or [])
            if item is not None
        ]
        request_schema = raw.get("requestBodySchema") or raw.get("request_body_schema") or {}
        response_schemas = raw.get("responseSchemas") or raw.get("response_schemas") or {}
        operations.append(
            ApiOperation(
                operation_id=_operation_id(method, path, raw),
                method=method,
                path=path,
                summary=str(raw.get("summary") or ""),
                description=str(raw.get("description") or ""),
                tags=[str(item) for item in raw.get("tags") or []],
                parameters=parameters,
                request_body_required=bool(
                    raw.get("requestBodyRequired") or raw.get("request_body_required")
                ),
                request_body_schema=request_schema if isinstance(request_schema, dict) else {},
                response_schemas=response_schemas if isinstance(response_schemas, dict) else {},
                security=raw.get("security") if isinstance(raw.get("security"), list) else [],
            )
        )
    return operations


def parse_api_document(
    document: dict[str, Any] | str,
    *,
    operation_ids: list[str] | None = None,
) -> ApiDocumentParseResult:
    """Parse OpenAPI JSON/YAML or the platform's normalized operation payload."""

    try:
        value = _load_document(document)
        info = value.get("info") if isinstance(value.get("info"), dict) else {}
        operations = _parse_platform_operations(value)
        if not operations:
            paths = value.get("paths")
            if not isinstance(paths, dict):
                raise ValueError("OpenAPI document does not contain a paths object.")
            for path, path_item_raw in paths.items():
                path_item = _resolve_local_ref(value, path_item_raw)
                if not isinstance(path_item, dict):
                    continue
                path_parameters = path_item.get("parameters") or []
                for method in HTTP_METHODS:
                    raw_operation = path_item.get(method)
                    if not isinstance(raw_operation, dict):
                        continue
                    raw_parameters = [
                        *path_parameters,
                        *(raw_operation.get("parameters") or []),
                    ]
                    parameters = [
                        item
                        for item in (
                            _normalize_parameter(value, raw)
                            for raw in raw_parameters
                        )
                        if item is not None
                    ]
                    request_body = _resolve_local_ref(value, raw_operation.get("requestBody") or {})
                    swagger_body = next(
                        (
                            resolved
                            for resolved in (
                                _resolve_local_ref(value, raw) for raw in raw_parameters
                            )
                            if isinstance(resolved, dict) and resolved.get("in") == "body"
                        ),
                        {},
                    )
                    request_body_schema = _schema_from_content(
                        value,
                        request_body.get("content") if isinstance(request_body, dict) else {},
                    )
                    if not request_body_schema and isinstance(swagger_body, dict):
                        legacy_schema = _resolve_local_ref(value, swagger_body.get("schema") or {})
                        request_body_schema = (
                            legacy_schema if isinstance(legacy_schema, dict) else {}
                        )
                    response_schemas: dict[str, dict[str, Any]] = {}
                    responses = raw_operation.get("responses") or {}
                    if isinstance(responses, dict):
                        for status, response_raw in responses.items():
                            response = _resolve_local_ref(value, response_raw)
                            schema = _schema_from_content(
                                value,
                                response.get("content") if isinstance(response, dict) else {},
                            )
                            if not schema and isinstance(response, dict):
                                legacy_schema = _resolve_local_ref(
                                    value,
                                    response.get("schema") or {},
                                )
                                schema = legacy_schema if isinstance(legacy_schema, dict) else {}
                            response_schemas[str(status)] = schema
                    operations.append(
                        ApiOperation(
                            operation_id=_operation_id(method, str(path), raw_operation),
                            method=method.upper(),
                            path=str(path),
                            summary=str(raw_operation.get("summary") or ""),
                            description=str(raw_operation.get("description") or ""),
                            tags=[str(item) for item in raw_operation.get("tags") or []],
                            parameters=parameters,
                            request_body_required=bool(
                                (
                                    request_body.get("required")
                                    if isinstance(request_body, dict)
                                    else False
                                )
                                or (
                                    swagger_body.get("required")
                                    if isinstance(swagger_body, dict)
                                    else False
                                )
                            ),
                            request_body_schema=request_body_schema,
                            response_schemas=response_schemas,
                            security=(
                                raw_operation.get("security")
                                if isinstance(raw_operation.get("security"), list)
                                else value.get("security")
                                if isinstance(value.get("security"), list)
                                else []
                            ),
                        )
                    )

        requested = {item.strip() for item in operation_ids or [] if item.strip()}
        if requested:
            operations = [item for item in operations if item.operation_id in requested]
        if not operations:
            raise ValueError("No API operations matched the document or operation filter.")
        servers = [
            str(item.get("url") or "").strip()
            for item in value.get("servers") or []
            if isinstance(item, dict) and str(item.get("url") or "").strip()
        ]
        if not servers and str(value.get("host") or "").strip():
            host = str(value.get("host") or "").strip()
            base_path = str(value.get("basePath") or "").strip()
            if base_path and not base_path.startswith("/"):
                base_path = "/" + base_path
            schemes = [str(item).strip() for item in value.get("schemes") or [] if str(item).strip()]
            servers = [f"{scheme}://{host}{base_path}" for scheme in schemes or ["https"]]
        return ApiDocumentParseResult(
            success=True,
            title=str(info.get("title") or value.get("name") or "API"),
            version=str(info.get("version") or value.get("version") or ""),
            servers=servers,
            operations=operations,
            warnings=[] if value.get("openapi") or value.get("swagger") else [
                "The payload has no OpenAPI/Swagger version marker; parsed it as normalized operation data."
            ],
        )
    except Exception as exc:
        return ApiDocumentParseResult(success=False, error=str(exc))
