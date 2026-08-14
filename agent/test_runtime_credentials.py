from __future__ import annotations

import os
import threading
import time
import unittest
from unittest.mock import patch

from agent.runtime_credentials import runtime_execution_guard, scoped_runtime_credentials


class ScopedRuntimeCredentialTests(unittest.TestCase):
    def test_restores_environment_and_ignores_unapproved_keys(self) -> None:
        original_password = os.environ.get("TEST_PASSWORD")
        original_openai_key = os.environ.get("OPENAI_API_KEY")
        with patch.dict(os.environ, {"TEST_USERNAME": "before"}, clear=False):
            with scoped_runtime_credentials(
                {
                    "TEST_USERNAME": "platform-user",
                    "TEST_PASSWORD": "platform-secret",
                    "TEST_AUTH_STRATEGY": "password_login",
                    "TEST_CAPTCHA": "1",
                    "TEST_PHONE": "13800000000",
                    "TEST_SMS_CODE": "123456",
                    "OPENAI_API_KEY": "must-not-change",
                }
            ):
                self.assertEqual("password_login", os.environ.get("TEST_AUTH_STRATEGY"))
                self.assertEqual("platform-user", os.environ.get("TEST_USERNAME"))
                self.assertEqual("platform-secret", os.environ.get("TEST_PASSWORD"))
                self.assertEqual("1", os.environ.get("TEST_CAPTCHA"))
                self.assertEqual("13800000000", os.environ.get("TEST_PHONE"))
                self.assertEqual("123456", os.environ.get("TEST_SMS_CODE"))
                self.assertTrue(os.environ.get("OPENAI_API_KEY") == original_openai_key)

            self.assertEqual("before", os.environ.get("TEST_USERNAME"))
            self.assertTrue(os.environ.get("TEST_PASSWORD") == original_password)

    def test_other_agent_job_waits_until_sensitive_scope_is_restored(self) -> None:
        original_password = os.environ.get("TEST_PASSWORD")
        entered = threading.Event()
        release = threading.Event()
        observed: list[str | None] = []

        def credentialed_job() -> None:
            with scoped_runtime_credentials({"TEST_PASSWORD": "one-run-only"}):
                entered.set()
                release.wait(timeout=5)

        def ordinary_job() -> None:
            entered.wait(timeout=5)
            with runtime_execution_guard():
                observed.append(os.environ.get("TEST_PASSWORD"))

        first = threading.Thread(target=credentialed_job)
        second = threading.Thread(target=ordinary_job)
        first.start()
        second.start()
        self.assertTrue(entered.wait(timeout=2))
        time.sleep(0.05)
        self.assertEqual([], observed)
        release.set()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertEqual(1, len(observed))
        self.assertTrue(observed[0] == original_password)

    def test_missing_platform_password_cannot_fall_back_to_agent_dotenv(self) -> None:
        with patch.dict(os.environ, {"TEST_PASSWORD": "local-fallback"}, clear=False):
            with scoped_runtime_credentials({"TEST_BASE_URL": "https://platform.example"}):
                self.assertIsNone(os.environ.get("TEST_PASSWORD"))
            self.assertEqual("local-fallback", os.environ.get("TEST_PASSWORD"))

    def test_explicit_platform_mode_can_reuse_only_local_fixed_captcha(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TEST_USERNAME": "must-not-fallback",
                "TEST_PASSWORD": "must-not-fallback",
                "TEST_CAPTCHA": "1",
                "AGENT_PLATFORM_ALLOW_LOCAL_CAPTCHA_FALLBACK": "true",
            },
            clear=False,
        ):
            with scoped_runtime_credentials(
                {
                    "TEST_BASE_URL": "https://platform.example",
                    "TEST_AUTH_STRATEGY": "password_login",
                }
            ):
                self.assertIsNone(os.environ.get("TEST_USERNAME"))
                self.assertIsNone(os.environ.get("TEST_PASSWORD"))
                self.assertEqual("1", os.environ.get("TEST_CAPTCHA"))


    def test_public_page_does_not_inherit_local_fixed_captcha(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TEST_CAPTCHA": "1",
                "AGENT_PLATFORM_ALLOW_LOCAL_CAPTCHA_FALLBACK": "true",
            },
            clear=False,
        ):
            with scoped_runtime_credentials({"TEST_BASE_URL": "https://public.example"}):
                self.assertIsNone(os.environ.get("TEST_CAPTCHA"))

if __name__ == "__main__":
    unittest.main()
