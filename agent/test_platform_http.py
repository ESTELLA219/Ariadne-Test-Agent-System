from __future__ import annotations

import asyncio
from io import BytesIO
import os
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from agent.platform_mcp import PlatformHTTPGateway, _configured_http_target
from agent.service import _explicit_target_url_from_instruction


class RecordingPlatformHTTPGateway(PlatformHTTPGateway):
    def __init__(
        self,
        *,
        username: str = "tester@example.com",
        password_is_set: bool = True,
        revealed_password: str = "secret-pass",
    ) -> None:
        super().__init__(base_url="http://platform.test")
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.username = username
        self.password_is_set = password_is_set
        self.revealed_password = revealed_password

    async def _request_json(self, method, path, *, body=None, query=None):  # type: ignore[override]
        self.calls.append((method, path, {"body": body or {}, "query": query or {}}))
        if path.endswith("/workbench"):
            return {
                "defaultEnvironmentId": "env-1",
                "environments": [
                    {
                        "id": "env-1",
                        "baseUrl": "https://target.example",
                        "defaultAccountId": "account-1",
                        "loginConfig": {
                            "loginBodyTemplate": '{"username":"{{username}}","password":"{{password}}","imageCode":"1"}'
                        },
                    },
                    {
                        "id": "env-public",
                        "baseUrl": "https://www.baidu.com",
                        "defaultAccountId": "",
                    },
                ],
            }
        if path.endswith("/accounts"):
            return {
                "accounts": [
                    {
                        "id": "account-1",
                        "status": "active",
                        "tokenSource": "password_login",
                        "username": self.username,
                        "password": {"isSet": self.password_is_set},
                        "manualToken": {"isSet": True},
                        "cachedToken": {"isSet": True},
                    }
                ]
            }
        if path.endswith("/reveal"):
            reveal = {"manualToken": "secret-token"}
            if self.revealed_password:
                reveal["password"] = self.revealed_password
            return {"reveal": reveal}
        raise AssertionError(f"Unexpected request: {method} {path}")


class PlatformHTTPGatewayTests(unittest.TestCase):
    def test_extracts_explicit_target_url_from_case_goal(self) -> None:
        self.assertEqual(
            "https://www.baidu.com",
            _explicit_target_url_from_instruction("Visit target URL https://www.baidu.com, then verify the home page."),
        )

    def test_extracts_scheme_less_target_domain_from_case_goal(self) -> None:
        self.assertEqual(
            "https://www.baidu.com",
            _explicit_target_url_from_instruction("Open target URL www.baidu.com and verify the home page."),
        )

    def test_ignores_non_target_reference_url_in_case_goal(self) -> None:
        self.assertEqual("", _explicit_target_url_from_instruction("Compare the footer link https://docs.example.com."))

    def test_does_not_treat_evidence_filename_as_scheme_less_target_url(self) -> None:
        self.assertEqual(
            "",
            _explicit_target_url_from_instruction(
                "Open the site inspection detail and save evidence TC-0004-site-inspection-detail-open.png."
            ),
        )

    def test_still_accepts_multi_label_target_next_to_artifact_like_word(self) -> None:
        self.assertEqual(
            "https://test.assets.example",
            _explicit_target_url_from_instruction("Open target URL test.assets.example and capture result.png."),
        )

    def test_resolves_environment_and_sensitive_account_values_in_memory(self) -> None:
        gateway = RecordingPlatformHTTPGateway()
        self.assertEqual("", _explicit_target_url_from_instruction("Compare the footer link docs.example.com."))


        context = asyncio.run(gateway.resolve_runtime_context(project_id="project-1"))

        self.assertEqual("env-1", context.environment_id)
        self.assertEqual("account-1", context.account_id)
        self.assertEqual("https://target.example", context.runtime_env["TEST_BASE_URL"])
        self.assertEqual("password_login", context.runtime_env["TEST_AUTH_STRATEGY"])
        self.assertEqual("tester@example.com", context.runtime_env["TEST_USERNAME"])
        self.assertEqual("secret-pass", context.runtime_env["TEST_PASSWORD"])
        self.assertEqual("1", context.runtime_env["TEST_CAPTCHA"])
        self.assertNotIn("TEST_AUTH_TOKEN", context.runtime_env)
        self.assertNotIn("secret-pass", repr(context))
        reveal_call = gateway.calls[-1]
        self.assertEqual(
            ["password"],
            reveal_call[2]["body"]["fields"],  # type: ignore[index]
        )

    def test_explicit_case_target_overrides_stale_selected_environment(self) -> None:
        gateway = RecordingPlatformHTTPGateway()

        context = asyncio.run(
            gateway.resolve_runtime_context(
                project_id="project-1",
                environment_id="env-1",
                account_id="account-1",
                target_url="https://www.baidu.com/",
            )
        )

        self.assertEqual("env-public", context.environment_id)
        self.assertEqual("", context.account_id)
        self.assertEqual("https://www.baidu.com", context.base_url)
        self.assertEqual("env-1", context.requested_environment_id)
        self.assertTrue(context.environment_overridden_by_target_url)
        self.assertNotIn("TEST_AUTH_STRATEGY", context.runtime_env)
        self.assertEqual(1, len(gateway.calls))

    def test_explicit_case_target_without_matching_environment_fails_early(self) -> None:
        gateway = RecordingPlatformHTTPGateway()

        with self.assertRaisesRegex(RuntimeError, "\u76ee\u6807\u5730\u5740\u4e0e\u6240\u9009\u5e73\u53f0\u73af\u5883\u4e0d\u4e00\u81f4"):
            asyncio.run(
                gateway.resolve_runtime_context(
                    project_id="project-1",
                    environment_id="env-1",
                    target_url="https://unregistered.example/",
                )
            )

    def test_password_login_requires_platform_password(self) -> None:
        gateway = RecordingPlatformHTTPGateway(password_is_set=False)

        with self.assertRaisesRegex(RuntimeError, "password login is not fully configured"):
            asyncio.run(gateway.resolve_runtime_context(project_id="project-1"))

    def test_registered_target_keeps_headers_server_side(self) -> None:
        targets = (
            '{"desktop-a":{"base_url":"http://10.0.0.8:3000",'
            '"headers":{"Authorization":"Bearer platform-secret"},"timeout_seconds":12}}'
        )
        with patch.dict(
            os.environ,
            {
                "AGENT_PLATFORM_TARGETS_JSON": targets,
                "AGENT_ALLOW_INSECURE_PLATFORM_HTTP": "true",
            },
            clear=False,
        ):
            url, headers, timeout = _configured_http_target(target_id="desktop-a")

        self.assertEqual("http://10.0.0.8:3000", url)
        self.assertEqual("Bearer platform-secret", headers["Authorization"])
        self.assertEqual(12, timeout)

    def test_rejects_unregistered_dynamic_target_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Dynamic platform URLs are disabled"):
                _configured_http_target(base_url="http://10.0.0.9:3000")

    def test_reveal_http_500_explains_platform_secret_boundary(self) -> None:
        gateway = PlatformHTTPGateway(base_url="http://platform.test")
        payload = BytesIO(
            b'{"error":{"code":"INTERNAL_ERROR","message":"Internal server error."}}'
        )
        error = HTTPError(
            "http://platform.test/api/projects/project-1/accounts/account-1/reveal",
            500,
            "Internal Server Error",
            hdrs=None,
            fp=payload,
        )

        with patch("agent.platform_mcp.urlopen", side_effect=error):
            with self.assertRaisesRegex(
                RuntimeError,
                "platform did not release the selected account password/token",
            ):
                gateway._request_json_sync(
                    "POST",
                    "/api/projects/project-1/accounts/account-1/reveal",
                    body={"fields": ["password"]},
                )

    def test_save_ui_case_definition_uses_workbench_contract(self) -> None:
        gateway = PlatformHTTPGateway(base_url="http://platform.test")
        calls: list[tuple[str, str, dict[str, object]]] = []

        async def fake_request(method, path, *, body=None, query=None):
            calls.append((method, path, body or {}))
            return {"version": {"id": "version-1"}}

        gateway._request_json = fake_request  # type: ignore[method-assign]
        result = asyncio.run(
            gateway.save_ui_case_definition(
                case_id="case-1",
                source="import { test } from '@playwright/test';",
                change_summary="verified",
                name="Refund flow",
                description="Buy and refund a ticket.",
                precondition="Logged in.",
                steps=[
                    {"id": "step-1", "action": "Click Buy", "expectedResult": "Ticket created"},
                    {"id": "step-2", "action": "Click Refund", "expectedResult": "Refunded"},
                ],
            )
        )

        self.assertEqual({"version": {"id": "version-1"}}, result)
        self.assertEqual("POST", calls[0][0])
        self.assertEqual("/api/cases/case-1/workbench-save", calls[0][1])
        self.assertEqual("Refund flow", calls[0][2]["name"])
        self.assertEqual(2, len(calls[0][2]["steps"]))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
