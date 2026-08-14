"""Classify high-confidence page states that block an undeclared test flow."""

from __future__ import annotations

import json
import re

from .safety import redact_sensitive_text


BLOCKING_CONDITION_PREFIX = "[AGENT_BLOCKING_CONDITION]"


def _without_test_source(text: str) -> str:
    return re.split(r"(?m)^# Test source\s*$", str(text or ""), maxsplit=1)[0]


def _goal_mentions(instruction: str, patterns: tuple[str, ...]) -> bool:
    lowered = str(instruction or "").lower()
    return any(pattern in lowered for pattern in patterns)


def _condition(
    *,
    category: str,
    title: str,
    message: str,
    impact: str,
    recommendation: str,
    url: str = "",
) -> dict[str, str]:
    return {
        "category": category,
        "title": redact_sensitive_text(title),
        "message": redact_sensitive_text(message),
        "impact": redact_sensitive_text(impact),
        "recommendation": redact_sensitive_text(recommendation),
        "url": str(url or "").strip(),
    }


def extract_unexpected_blocking_conditions(
    instruction: str,
    *texts: str,
) -> list[dict[str, str]]:
    """Return only blockers that are both visible in evidence and absent from the goal.

    Error-context test-source sections are excluded so generated fallback code that
    merely mentions a dialog cannot be mistaken for proof that the dialog appeared.
    """

    conditions: list[dict[str, str]] = []
    evidence_parts: list[str] = []
    for raw_text in texts:
        raw = str(raw_text or "")
        evidence_parts.append(_without_test_source(raw))
        for line in raw.splitlines():
            if BLOCKING_CONDITION_PREFIX not in line:
                continue
            payload = line.split(BLOCKING_CONDITION_PREFIX, 1)[1].strip()
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("category"):
                conditions.append(
                    _condition(
                        category=str(parsed.get("category") or "unexpected_page_blocker"),
                        title=str(parsed.get("title") or "意外页面阻断"),
                        message=str(parsed.get("message") or "页面出现了 Test Goal 未声明的阻断状态。"),
                        impact=str(parsed.get("impact") or "主测试流程无法继续。"),
                        recommendation=str(parsed.get("recommendation") or "处理页面阻断状态后重新运行 Auto。"),
                        url=str(parsed.get("url") or ""),
                    )
                )

    evidence = "\n".join(part for part in evidence_parts if part.strip())
    lower = evidence.lower()

    password_goal_patterns = (
        "重置密码",
        "修改密码",
        "更新密码",
        "密码过期",
        "reset password",
        "change password",
        "update password",
        "password expired",
    )
    password_title = re.search(r"重置密码|修改密码|密码(?:已)?过期|reset password|change password", evidence, re.I)
    password_message = re.search(
        r"检测到您的密码长期未更新[^\n]{0,100}?请及时更新密码"
        r"|密码[^\n]{0,40}?(?:长期未更新|已过期|必须修改|需要修改)"
        r"|password[^\n]{0,60}?(?:expired|change required|must be changed)",
        evidence,
        re.I,
    )
    if password_title and password_message and not _goal_mentions(instruction, password_goal_patterns):
        exact_message = re.sub(r"\s+", " ", password_message.group(0)).strip()
        conditions.append(
            _condition(
                category="forced_password_reset",
                title="重置密码",
                message=exact_message or "检测到测试账号密码长期未更新，系统要求先更新密码。",
                impact="登录后的业务页面未开放，当前 Test Goal 主流程无法继续。",
                recommendation="请测试环境管理员先更新该测试账号密码，或更换一个没有强制改密状态的测试账号后重新运行 Auto。",
            )
        )

    account_goal_patterns = (
        "账号锁定",
        "账户锁定",
        "账号停用",
        "账户停用",
        "account locked",
        "account disabled",
    )
    account_blocker = re.search(
        r"(?:账号|账户)[^\n]{0,40}?(?:锁定|停用|禁用)"
        r"|登录失败次数过多[^\n]{0,40}?锁定"
        r"|account[^\n]{0,40}?(?:locked|disabled|suspended)",
        evidence,
        re.I,
    )
    if account_blocker and not _goal_mentions(instruction, account_goal_patterns):
        conditions.append(
            _condition(
                category="account_locked_or_disabled",
                title="测试账号不可用",
                message=re.sub(r"\s+", " ", account_blocker.group(0)).strip(),
                impact="当前测试账号无法完成登录，业务步骤无法继续。",
                recommendation="请解锁或启用该测试账号，或切换到可用账号后重新运行 Auto。",
            )
        )

    verification_goal_patterns = (
        "实名认证",
        "身份验证",
        "二次认证",
        "绑定手机",
        "mfa",
        "otp",
        "identity verification",
    )
    verification_blocker = re.search(
        r"(?:请先|必须|需要)[^\n]{0,30}?(?:实名认证|身份验证|二次认证|绑定手机)"
        r"|(?:mfa|otp|identity verification)[^\n]{0,50}?(?:required|must|needed)",
        evidence,
        re.I,
    )
    if verification_blocker and not _goal_mentions(instruction, verification_goal_patterns):
        conditions.append(
            _condition(
                category="required_identity_verification",
                title="需要额外身份验证",
                message=re.sub(r"\s+", " ", verification_blocker.group(0)).strip(),
                impact="当前测试缺少完成额外认证所需的人工信息，主流程无法继续。",
                recommendation="请先完成测试账号所需的身份验证，或为测试环境配置可自动化的认证方式。",
            )
        )

    unique: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in conditions:
        key = (item.get("category", ""), item.get("message", ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def blocking_condition_summary_zh(condition: dict[str, str]) -> str:
    title = str(condition.get("title") or "意外页面阻断").strip()
    message = str(condition.get("message") or "页面出现了 Test Goal 未声明的阻断状态。").strip()
    impact = str(condition.get("impact") or "主测试流程无法继续。").strip()
    return f"测试未通过：页面出现“{title}”阻断窗口。原因：{message} 影响：{impact}"