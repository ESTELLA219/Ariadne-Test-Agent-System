"""Failure classification strategy for platform-native Karate API runs."""

from __future__ import annotations

import json
import re
from typing import Any

from .api_models import ApiFailureAnalysis


def _matching_lines(text: str, pattern: str, *, limit: int = 3) -> list[str]:
    values: list[str] = []
    for line in text.splitlines():
        if re.search(pattern, line, flags=re.I):
            cleaned = " ".join(line.split()).strip()
            if cleaned and cleaned not in values:
                values.append(cleaned[:500])
        if len(values) >= limit:
            break
    return values


def _runner_text(payload: dict[str, Any]) -> str:
    parts = [
        str(payload.get("summary") or ""),
        str(payload.get("logs") or payload.get("stdout") or ""),
        str(payload.get("stderr") or ""),
        str(payload.get("error") or ""),
    ]
    for key in ("assertionFailures", "assertion_failures", "stepResults", "step_results"):
        value = payload.get(key)
        if value:
            parts.append(json.dumps(value, ensure_ascii=False, default=str))
    return "\n".join(part for part in parts if part).strip()


def analyze_api_failure(
    *,
    success: bool = False,
    stdout: str = "",
    stderr: str = "",
    error: str = "",
    runner: dict[str, Any] | None = None,
) -> ApiFailureAnalysis:
    payload = runner or {}
    status = str(payload.get("status") or "").lower()
    success = success or status == "passed" or bool(payload.get("success"))
    if success:
        return ApiFailureAnalysis(
            category="passed",
            summary="The platform Karate Runner passed; no API repair is required.",
            owner="none",
        )

    combined = "\n".join(
        part for part in (_runner_text(payload), stdout, stderr, error) if part
    ).strip()
    lower = combined.lower()

    if re.search(
        r"failed to launch karate|spawn(?:sync)?\s+.*enoent|unable to access jarfile|"
        r"could not find java",
        lower,
    ):
        return ApiFailureAnalysis(
            category="service_unavailable",
            summary="The platform Karate Runner cannot start because its Java executable or Karate JAR path is invalid for the host operating system.",
            owner="api_environment",
            retryable=False,
            evidence=_matching_lines(
                combined,
                r"failed to launch karate|spawn(?:sync)?.*enoent|jarfile|find java",
            ),
            recommendations=[
                "Configure a Java 21+ executable and Karate JAR path in the platform runner process.",
                "Do not retry Planner or Karate Generator; generated .feature source is not the cause.",
            ],
        )

    if re.search(
        r"connection refused|connectexception|unknownhostexception|timed?\s*out|"
        r"sockettimeout|no route to host|name or service not known|failed to connect|"
        r"econnrefused|enotfound|eai_again|etimedout",
        lower,
    ):
        return ApiFailureAnalysis(
            category="service_unavailable",
            summary="The platform Karate runtime or target API is unavailable because of launch, DNS, connection, or timeout failure.",
            owner="api_environment",
            retryable=True,
            evidence=_matching_lines(
                combined,
                r"connection refused|connectexception|unknownhost|timed?\s*out|no route|failed to connect|econnrefused|enotfound|etimedout",
            ),
            recommendations=["Restore the platform Karate runtime, environment, or target service, then rerun the same version."],
        )

    if re.search(
        r"mismatched input|no step-definition method match found|karateexception.*parse|"
        r"syntax error|feature file.*(?:invalid|error)|not a valid feature",
        lower,
    ):
        return ApiFailureAnalysis(
            category="source_invalid",
            summary="The generated Karate feature is syntactically invalid or uses an unsupported step.",
            owner="karate_generator",
            evidence=_matching_lines(
                combined,
                r"mismatched input|step-definition|karateexception|syntax error|feature file",
            ),
            recommendations=["Regenerate the .feature with Karate Generator and keep platform runtime variables intact."],
        )

    auth_status = re.search(
        r"(?:status(?: code)?(?: was|:|=)?|responseStatus\D{0,20})(401|403)\b|"
        r"\b(401|403)\b.*(?:unauthori[sz]ed|forbidden)",
        combined,
        flags=re.I,
    )
    if auth_status:
        code = next((item for item in auth_status.groups() if item), "401/403")
        return ApiFailureAnalysis(
            category="authentication_failure",
            summary=f"The API returned HTTP {code}; platform-managed authentication or authorization was rejected.",
            owner="api_environment",
            evidence=_matching_lines(combined, r"401|403|unauthori[sz]ed|forbidden"),
            recommendations=[
                "Verify the selected platform account and environment header templates.",
                "Do not hard-code replacement credentials in the Karate feature.",
            ],
        )

    if re.search(
        r"responseStatus|status code was|expected status|status mismatch|"
        r"status\s+\d+.*(?:failed|expected|actual)",
        combined,
        flags=re.I,
    ):
        return ApiFailureAnalysis(
            category="status_code_mismatch",
            summary="The actual HTTP status is outside the API Planner's accepted statuses.",
            owner="api_contract",
            evidence=_matching_lines(
                combined,
                r"responseStatus|status code was|expected status|status mismatch|status\s+\d+",
            ),
            recommendations=["Compare the deployed endpoint behavior with the documented response statuses."],
        )

    if re.search(
        r"match failed|schema mismatch|data types? don't match|path: \$|"
        r"actual:.*expected:|not equal.*response",
        lower,
    ):
        return ApiFailureAnalysis(
            category="schema_mismatch",
            summary="The response body does not match the Karate assertions derived from the API schema.",
            owner="api_contract",
            evidence=_matching_lines(
                combined,
                r"match failed|schema|data type|actual:|expected:|path:",
            ),
            recommendations=[
                "Compare the deployed response contract with the imported OpenAPI schema.",
                "Regenerate only if the selected response schema is outdated or mapped incorrectly.",
            ],
        )

    if re.search(r"json.*(?:parse|invalid)|not valid json|response body|unexpected character", lower):
        return ApiFailureAnalysis(
            category="response_body_mismatch",
            summary="The endpoint returned a body that could not satisfy the expected JSON response assertions.",
            owner="api_service",
            evidence=_matching_lines(combined, r"json|response body|unexpected character"),
            recommendations=["Inspect the response content type and upstream error payload."],
        )

    if re.search(r"\b(?:400|404|405|415|422)\b", lower):
        return ApiFailureAnalysis(
            category="request_invalid",
            summary="The service rejected the generated path, method, media type, or payload.",
            owner="karate_generator",
            evidence=_matching_lines(combined, r"400|404|405|415|422"),
            recommendations=["Compare generated path, query, headers, and request body with the API plan."],
        )

    return ApiFailureAnalysis(
        category="unknown",
        summary="The Karate API failure could not be classified from the available platform report.",
        owner="karate_generator",
        evidence=[combined[-1000:]] if combined else [],
        recommendations=["Preserve the platform Karate logs and rerun API Failure Analyzer with the full report."],
    )
