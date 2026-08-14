"""Per-run credential isolation for platform-triggered Agent workflows."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from collections.abc import Iterator, Mapping


_RUNTIME_ENV_LOCK = threading.RLock()
_ALLOWED_RUNTIME_KEYS = frozenset(
    {
        "TEST_AUTH_STRATEGY",
        "TEST_BASE_URL",
        "TEST_CAPTCHA",
        "TEST_MFA_CODE",
        "TEST_OTP",
        "TEST_PHONE",
        "TEST_USERNAME",
        "TEST_PASSWORD",
        "TEST_SMS_CODE",
        "TEST_TOKEN",
        "TEST_AUTH_TOKEN",
    }
)


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


@contextmanager
def runtime_execution_guard() -> Iterator[None]:
    """Serialize every Agent job with credentialed platform jobs."""
    with _RUNTIME_ENV_LOCK:
        yield


def effective_runtime_credentials(values: Mapping[str, str]) -> dict[str, str]:
    """Resolve the exact in-memory values used by one platform Auto run.

    The returned mapping is safe to pass between Agent stages but must never be
    serialized. It includes the opt-in fixed captcha fallback while preserving
    the rule that account credentials and tokens never fall back locally.
    """
    with _RUNTIME_ENV_LOCK:
        cleaned = {
            key: str(value)
            for key, value in values.items()
            if key in _ALLOWED_RUNTIME_KEYS and str(value)
        }
        if (
            cleaned.get("TEST_AUTH_STRATEGY", "").strip().lower() in {"password_login", "username_password"}
            and "TEST_CAPTCHA" not in cleaned
            and os.environ.get("TEST_CAPTCHA")
            and _truthy(os.getenv("AGENT_PLATFORM_ALLOW_LOCAL_CAPTCHA_FALLBACK"))
        ):
            cleaned["TEST_CAPTCHA"] = str(os.environ["TEST_CAPTCHA"])
        return cleaned


@contextmanager
def scoped_runtime_credentials(values: Mapping[str, str]) -> Iterator[None]:
    """Temporarily expose one platform account to legacy Agent stages.

    Planner/browser setup still reads process environment variables.  A single
    process-wide lock therefore covers the whole credentialed Auto run, which
    prevents concurrent platform tenants from observing one another's values.
    The previous environment is restored even when the workflow fails.
    """
    with _RUNTIME_ENV_LOCK:
        cleaned = effective_runtime_credentials(values)
        previous = {key: os.environ.get(key) for key in _ALLOWED_RUNTIME_KEYS}
        try:
            for key in _ALLOWED_RUNTIME_KEYS:
                if key in cleaned:
                    os.environ[key] = cleaned[key]
                else:
                    # A missing platform field must never fall back to a
                    # different account left in the Agent's local .env.
                    os.environ.pop(key, None)
            yield
        finally:
            for key, old_value in previous.items():
                if old_value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_value
