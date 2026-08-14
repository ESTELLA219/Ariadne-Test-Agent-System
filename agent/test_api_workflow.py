from __future__ import annotations

import re
import unittest

from agent.api_document_parser import parse_api_document
from agent.api_failure_analyzer import analyze_api_failure
from agent.api_generator import generate_karate_test, validate_karate_feature_source
from agent.api_planner import plan_api_tests
from agent.strategy_agents import APIPlanningStrategy, Generator, KarateGenerationStrategy, Planner


OPENAPI = {
    "openapi": "3.0.0",
    "info": {"title": "Orders", "version": "1.0"},
    "paths": {
        "/orders/{orderId}": {
            "get": {
                "operationId": "getOrder",
                "security": [{"bearerAuth": []}],
                "parameters": [
                    {
                        "name": "orderId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "minLength": 1},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["id"],
                                    "properties": {"id": {"type": "string"}},
                                }
                            }
                        },
                    }
                },
            }
        }
    },
}


class ApiWorkflowTest(unittest.IsolatedAsyncioTestCase):
    def test_document_parser_extracts_endpoint_and_schema(self) -> None:
        result = parse_api_document(OPENAPI)

        self.assertTrue(result.success)
        self.assertEqual(result.title, "Orders")
        self.assertEqual(len(result.operations), 1)
        self.assertEqual(result.operations[0].operation_id, "getOrder")
        self.assertEqual(result.operations[0].response_schemas["200"]["type"], "object")

    def test_document_parser_supports_swagger_2_yaml_body_and_response_schemas(self) -> None:
        result = parse_api_document(
            """swagger: '2.0'
info:
  title: Legacy Orders
  version: '1.0'
host: api.example.test
basePath: /v1
schemes: [https]
paths:
  /orders:
    post:
      operationId: createOrder
      parameters:
        - in: body
          name: body
          required: true
          schema:
            type: object
            required: [name]
            properties:
              name: { type: string }
      responses:
        '201':
          description: created
          schema:
            type: object
            properties:
              id: { type: string }
"""
        )

        self.assertTrue(result.success, result.error)
        self.assertEqual(["https://api.example.test/v1"], result.servers)
        operation = result.operations[0]
        self.assertTrue(operation.request_body_required)
        self.assertEqual("object", operation.request_body_schema["type"])
        self.assertEqual("object", operation.response_schemas["201"]["type"])

    def test_planner_covers_positive_negative_boundary_and_auth(self) -> None:
        plan = plan_api_tests(document=OPENAPI)

        self.assertTrue(plan.success)
        self.assertEqual(
            {item.category for item in plan.scenarios},
            {"positive", "negative", "boundary", "auth"},
        )
        negative = next(item for item in plan.scenarios if item.category == "negative")
        self.assertEqual("/orders", negative.path)

    def test_planner_preserves_documented_success_status_without_response_schema(self) -> None:
        plan = plan_api_tests(
            document={
                "openapi": "3.0.0",
                "info": {"title": "Delete API", "version": "1"},
                "paths": {
                    "/orders/{orderId}": {
                        "delete": {
                            "operationId": "deleteOrder",
                            "parameters": [
                                {
                                    "name": "orderId",
                                    "in": "path",
                                    "required": True,
                                    "schema": {"type": "string"},
                                }
                            ],
                            "responses": {"204": {"description": "deleted"}},
                        }
                    }
                },
            }
        )

        positive = next(item for item in plan.scenarios if item.category == "positive")
        self.assertEqual([204], positive.expected_statuses)

    def test_generator_emits_platform_native_karate_feature(self) -> None:
        plan = plan_api_tests(document=OPENAPI)
        generated = generate_karate_test(plan=plan, suite_name="Orders API")

        self.assertTrue(generated.success, generated.error)
        self.assertTrue(generated.source.startswith("Feature: Orders API\n"))
        self.assertEqual(generated.source.count("Scenario:"), 4)
        self.assertIn("Given url baseUrl", generated.source)
        self.assertIn("And headers platformHeaders", generated.source)
        self.assertIn("When method get", generated.source)
        self.assertIn('And match response contains {"id":"#string"}', generated.source)
        self.assertNotIn("@playwright/test", generated.source)
        self.assertNotIn("APIRequestContext", generated.source)
        self.assertIsNone(validate_karate_feature_source(generated.source))

        auth_block = re.search(
            r"Scenario: GET /orders/\{orderId\} without authorization(?P<body>.*?)(?:\n\s*@api|\Z)",
            generated.source,
            flags=re.S,
        )
        self.assertIsNotNone(auth_block)
        self.assertNotIn("platformHeaders", auth_block.group("body"))

    def test_karate_validation_requires_platform_base_url_and_raw_feature(self) -> None:
        self.assertIn(
            "baseUrl",
            validate_karate_feature_source(
                "Feature: bad\nScenario: bad\n  Given url 'https://example.test'\n  When method get\n",
                require_platform_runtime=True,
            )
            or "",
        )
        self.assertIsNone(
            validate_karate_feature_source(
                "Feature: reusable\nScenario: delegated\n  * call read('classpath:common.feature')\n"
            )
        )
        self.assertIn(
            "raw .feature",
            validate_karate_feature_source(
                "```gherkin\nFeature: bad\nScenario: bad\nGiven url baseUrl\nWhen method get\n```"
            )
            or "",
        )

    def test_failure_analyzer_routes_karate_status_schema_auth_source_and_service(self) -> None:
        self.assertEqual(
            analyze_api_failure(
                runner={
                    "status": "failed",
                    "summary": "Karate run failed",
                    "stepResults": ["match [200] contains responseStatus failed; status code was: 500"],
                }
            ).category,
            "status_code_mismatch",
        )
        self.assertEqual(
            analyze_api_failure(stderr="match failed: actual: { id: 1 }, expected: { id: '#string' }").category,
            "schema_mismatch",
        )
        self.assertEqual(
            analyze_api_failure(stderr="status code was: 401, expected: 200 Unauthorized").category,
            "authentication_failure",
        )
        self.assertEqual(
            analyze_api_failure(stderr="mismatched input '<EOF>' in feature file").category,
            "source_invalid",
        )
        service = analyze_api_failure(stderr="java.net.ConnectException: Connection refused")
        self.assertEqual(service.category, "service_unavailable")
        self.assertTrue(service.retryable)
        runtime = analyze_api_failure(
            stderr="Failed to launch Karate standalone process (/missing/java): spawn ENOENT"
        )
        self.assertEqual(runtime.category, "service_unavailable")
        self.assertEqual(runtime.owner, "api_environment")

    async def test_shared_strategy_shells_run_api_and_karate_strategies(self) -> None:
        plan = await Planner(APIPlanningStrategy()).run(
            document=OPENAPI,
            instruction="",
            operation_ids=[],
            max_scenarios=20,
        )
        generated = await Generator(KarateGenerationStrategy()).run(
            plan=plan,
            suite_name="Orders API",
        )

        self.assertTrue(plan.success)
        self.assertTrue(generated.success)
        self.assertIn("Feature: Orders API", generated.source)


if __name__ == "__main__":
    unittest.main()
