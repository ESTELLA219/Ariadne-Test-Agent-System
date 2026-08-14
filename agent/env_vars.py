"""Helpers for recognizing environment-variable placeholders."""

from __future__ import annotations

import re


_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{2,}")
_QUOTE_PAIRS = {
    '"': '"',
    "'": "'",
    "`": "`",
    "\u201c": "\u201d",
    "\u2018": "\u2019",
}


def env_name_from_placeholder(value: str | None) -> str | None:
    """Return an env var name from placeholders such as ${TEST_CAPTCHA}."""

    if not value:
        return None

    cleaned = str(value).strip()
    had_env_syntax = False

    for _ in range(3):
        if len(cleaned) >= 2 and cleaned[0] in _QUOTE_PAIRS and cleaned[-1] == _QUOTE_PAIRS[cleaned[0]]:
            cleaned = cleaned[1:-1].strip()
            continue
        break

    if cleaned.startswith("${") and cleaned.endswith("}"):
        cleaned = cleaned[2:-1].strip()
        had_env_syntax = True

    if cleaned.startswith("process.env."):
        cleaned = cleaned.removeprefix("process.env.").strip()
        had_env_syntax = True

    if cleaned.startswith("{") and cleaned.endswith("}"):
        cleaned = cleaned.strip("{} ").strip()
        had_env_syntax = True

    if not _ENV_NAME_RE.fullmatch(cleaned):
        return None

    if had_env_syntax or "_" in cleaned or cleaned.startswith("TEST"):
        return cleaned
    return None


def credential_env_name_for_field(label: str) -> str | None:
    """Map a credential-like field label to the runtime environment variable used by generated tests."""

    normalized = re.sub(r"[\s_\-]+", "", str(label or "").lower())
    if any(marker in normalized for marker in ("captcha", "imagecode", "graphiccode", "\u56fe\u5f62\u9a8c\u8bc1\u7801")):
        return "TEST_CAPTCHA"
    if any(marker in normalized for marker in ("mfa", "2fa", "multifactor", "\u591a\u56e0\u5b50", "\u5b89\u5168\u7801")):
        return "TEST_MFA_CODE"
    if any(marker in normalized for marker in ("otp", "onetimepassword", "\u52a8\u6001\u53e3\u4ee4")):
        return "TEST_OTP"
    if any(
        marker in normalized
        for marker in ("smscode", "verificationcode", "verifycode", "\u77ed\u4fe1\u9a8c\u8bc1\u7801", "\u77ed\u4fe1\u7801", "\u9a8c\u8bc1\u7801", "\u6821\u9a8c\u7801")
    ):
        return "TEST_SMS_CODE"
    if any(marker in normalized for marker in ("password", "passwd", "pwd", "\u5bc6\u7801", "\u53e3\u4ee4")):
        return "TEST_PASSWORD"
    if any(marker in normalized for marker in ("phone", "mobile", "tel", "\u624b\u673a\u53f7", "\u624b\u673a")):
        return "TEST_PHONE"
    if any(
        marker in normalized
        for marker in ("username", "user", "account", "email", "mail", "\u7528\u6237\u540d", "\u8d26\u53f7", "\u5e10\u53f7", "\u8d26\u6237", "\u90ae\u7bb1")
    ):
        return "TEST_USERNAME"
    return None
