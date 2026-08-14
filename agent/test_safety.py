from __future__ import annotations

import json
import unittest

from agent.action_models import ActionPlan, LoginWithFields
from agent.action_schema import action_plan_to_json
from agent.safety import redact_sensitive_data, safe_json_dumps


class SafetyRedactionTests(unittest.TestCase):
    def test_action_dsl_redaction_preserves_nested_json_and_env_bindings(self) -> None:
        action_dsl = json.dumps(
            {
                "steps": [
                    {
                        "action": "login_with_fields",
                        "usernameEnv": "TEST_USERNAME",
                        "passwordEnv": "TEST_PASSWORD",
                        "captchaEnv": "TEST_CAPTCHA",
                    }
                ],
                "notes": [
                    "Contract normalizer removed an assertion not requested by the original user goal."
                ],
            },
            ensure_ascii=False,
        )

        stored = redact_sensitive_data({"action_dsl": action_dsl})
        parsed = json.loads(stored["action_dsl"])

        self.assertEqual("TEST_USERNAME", parsed["steps"][0]["usernameEnv"])
        self.assertEqual("TEST_PASSWORD", parsed["steps"][0]["passwordEnv"])
        self.assertEqual("TEST_CAPTCHA", parsed["steps"][0]["captchaEnv"])
        self.assertIn("original user <redacted>", parsed["notes"][0])

    def test_action_dsl_literal_security_codes_are_redacted(self) -> None:
        plan = ActionPlan(
            steps=[
                LoginWithFields(
                    action="login_with_fields",
                    username="user-a",
                    password="secret-a",
                    captcha="1234",
                    smsCode="5678",
                    otp="9012",
                    mfaCode="3456",
                )
            ]
        )

        payload = json.loads(action_plan_to_json(plan))
        step = payload["steps"][0]

        for key in ("username", "password", "captcha", "smsCode", "otp", "mfaCode"):
            self.assertEqual("<redacted>", step[key])

    def test_safe_json_dumps_preserves_nested_action_dsl_json(self) -> None:
        action_dsl = json.dumps(
            {
                "steps": [{"action": "login_with_fields", "usernameEnv": "TEST_USERNAME"}],
                "notes": ["not requested by the original user goal"],
            }
        )

        outer = json.loads(safe_json_dumps({"action_dsl": action_dsl}, max_length=10_000))
        inner = json.loads(outer["action_dsl"])

        self.assertEqual("TEST_USERNAME", inner["steps"][0]["usernameEnv"])
        self.assertIn("user <redacted>", inner["notes"][0])


if __name__ == "__main__":
    unittest.main()
