"""Semantic contract for business fields that require an existing value.

The contract is intentionally field-agnostic.  It applies to identifiers,
names, codes, phone-like business columns, and any other value that a case says
must already exist in the target system.  Explicit empty-value requirements are
kept separate and take precedence for the same field.
"""

from __future__ import annotations

import re
import hashlib
from dataclasses import dataclass

from .env_vars import credential_env_name_for_field, env_name_from_placeholder


_EXISTING_VALUE_PATTERN = re.compile(
    r"(?:已知存在|已存在|已有|现有|当前存在|真实存在|存在的|known\s+existing|"
    r"existing|already\s+exists?|currently\s+exists?)",
    flags=re.I,
)
_EXPLICIT_EMPTY_PATTERN = re.compile(
    r"(?:输入|填写|使用|设置为|保持|验证)?\s*(?:空值|空字符串|留空|为空|清空|不输入|"
    r"blank|empty(?:\s+value|string)?|clear(?:\s+the)?(?:\s+field)?|leave\s+blank)",
    flags=re.I,
)
_CLAUSE_SPLIT_PATTERN = re.compile(
    r"(?:[。！？!?；;\n]+|[,，]+|\b(?:and\s+then|and|then)\b|(?:并且|且|以及|同时|然后|随后|再在|再将|再输入))",
    flags=re.I,
)
_QUOTED_TEXT_PATTERN = re.compile(r"[\"'“”‘’]([^\"'“”‘’]{1,80})[\"'“”‘’]")
_CONTRACT_PATTERN = re.compile(
    r"EXISTING_VALUE\s+"
    r"field\s*=\s*(?P<fq>[\"'])(?P<field>.*?)(?P=fq)\s*;\s*"
    r"value\s*=\s*(?P<vq>[\"'])(?P<value>.*?)(?P=vq)\s*;\s*"
    r"source\s*=\s*(?P<sq>[\"'])(?P<source>.*?)(?P=sq)\s*;\s*"
    r"evidence\s*=\s*(?P<eq>[\"'])(?P<evidence>.*?)(?P=eq)",
    flags=re.I,
)
_GENERIC_LABEL_PARTS = (
    "请输入",
    "请填写",
    "输入",
    "填写",
    "筛选项",
    "筛选框",
    "搜索框",
    "查询项",
    "输入框",
    "字段",
    "field",
    "filter",
    "searchbox",
    "search",
    "query",
    "input",
    "pleaseenter",
)


@dataclass(frozen=True)
class ExistingValueEvidence:
    field: str
    value: str
    source: str
    evidence: str


def _clauses(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", part).strip()
        for part in _CLAUSE_SPLIT_PATTERN.split(str(text or ""))
        if re.sub(r"\s+", " ", part).strip()
    ]


def requirement_existing_clauses(text: str) -> list[str]:
    """Return per-field requirement clauses that demand an existing value."""

    return [
        clause
        for clause in _clauses(text)
        if _EXISTING_VALUE_PATTERN.search(clause)
        and not _EXPLICIT_EMPTY_PATTERN.search(clause)
    ]


def normalize_field_label(value: str) -> str:
    normalized = re.sub(r"[\s\-_:：/\\()（）\[\]【】]+", "", str(value or "").casefold())
    changed = True
    while changed and normalized:
        changed = False
        for part in _GENERIC_LABEL_PARTS:
            token = re.sub(r"\s+", "", part.casefold())
            if normalized.startswith(token):
                normalized = normalized[len(token) :]
                changed = True
            if normalized.endswith(token):
                normalized = normalized[: -len(token)]
                changed = True
    return normalized


def labels_match(left: str, right: str) -> bool:
    left_normalized = normalize_field_label(left)
    right_normalized = normalize_field_label(right)
    if not left_normalized or not right_normalized:
        return False
    if left_normalized == right_normalized:
        return True
    shorter, longer = sorted((left_normalized, right_normalized), key=len)
    minimum = 2 if re.search(r"[\u3400-\u9fff]", shorter) else 3
    return len(shorter) >= minimum and (longer.startswith(shorter) or longer.endswith(shorter))


def _clause_mentions_field(clause: str, field_label: str) -> bool:
    field = normalize_field_label(field_label)
    if not field:
        return False
    compact_clause = re.sub(r"[\s\-_:：/\\()（）\[\]【】]+", "", clause.casefold())
    if field in compact_clause:
        return True
    return any(labels_match(field_label, quoted) for quoted in _QUOTED_TEXT_PATTERN.findall(clause))


def field_requires_existing_value(text: str, field_label: str) -> bool:
    return any(
        _clause_mentions_field(clause, field_label)
        for clause in requirement_existing_clauses(text)
    )


def field_explicitly_allows_empty(text: str, field_label: str) -> bool:
    return any(
        _EXPLICIT_EMPTY_PATTERN.search(clause) and _clause_mentions_field(clause, field_label)
        for clause in _clauses(text)
    )


def field_is_search_or_filter(text: str, field_label: str) -> bool:
    normalized_label = normalize_field_label(field_label)
    if not normalized_label:
        return False
    markers = ("search", "query", "filter", "搜索", "查询", "筛选", "检索")
    for line in str(text or "").splitlines():
        compact = re.sub(r"[\s\-_:：/\\()（）\[\]【】]+", "", line.casefold())
        if normalized_label in compact and any(marker in line.casefold() for marker in markers):
            return True
    return False


def field_is_runtime_credential(text: str, field_label: str) -> bool:
    """Distinguish login credentials from similarly named business filters."""

    env_name = credential_env_name_for_field(field_label)
    if not env_name:
        return False
    if env_name in {
        "TEST_PASSWORD",
        "TEST_SMS_CODE",
        "TEST_CAPTCHA",
        "TEST_OTP",
        "TEST_MFA_CODE",
    }:
        return True
    login_markers = (
        "login",
        "log in",
        "sign in",
        "credential",
        "authenticate",
        "authentication",
        "登录",
        "登陆",
        "认证",
        "验证码登录",
        "账号密码",
    )
    relevant = [
        clause
        for clause in _clauses(text)
        if _clause_mentions_field(clause, field_label)
    ]
    corpus = "\n".join(relevant or _clauses(text)).casefold()
    return any(marker in corpus for marker in login_markers)


def is_concrete_business_value(value: str | None) -> bool:
    cleaned = str(value or "").strip()
    if not cleaned or env_name_from_placeholder(cleaned):
        return False
    if re.search(r"\{\{[^{}]+\}\}|\$\{[^{}]+\}|<[^<>]+>", cleaned):
        return False
    if _EXISTING_VALUE_PATTERN.fullmatch(cleaned):
        return False
    return not bool(
        re.fullmatch(
            r"(?:known|existing|sample|example|some|target|actual|expected|placeholder|todo|tbd)"
            r"(?:[_\- ]?[a-z0-9]+)*(?:value|name|id|code|number)?",
            cleaned,
            flags=re.I,
        )
    )


def parse_existing_value_evidence(plan_markdown: str) -> list[ExistingValueEvidence]:
    result: list[ExistingValueEvidence] = []
    seen: set[tuple[str, str, str, str]] = set()
    normalized_markdown = (
        str(plan_markdown or "")
        .replace("“", '"')
        .replace("”", '"')
        .replace("‘", "'")
        .replace("’", "'")
    )
    for match in _CONTRACT_PATTERN.finditer(normalized_markdown):
        item = ExistingValueEvidence(
            field=match.group("field").strip(),
            value=match.group("value").strip(),
            source=match.group("source").strip(),
            evidence=match.group("evidence").strip(),
        )
        if (
            normalize_field_label(item.field)
            and is_concrete_business_value(item.value)
            and item.source
            and item.evidence
        ):
            key = (item.field, item.value, item.source, item.evidence)
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
    return result


def evidence_for_field(plan_markdown: str, field_label: str) -> ExistingValueEvidence | None:
    matches = [
        item
        for item in parse_existing_value_evidence(plan_markdown)
        if labels_match(item.field, field_label)
    ]
    return matches[0] if len(matches) == 1 else None


def _field_hint_from_clause(clause: str) -> str:
    quoted = [value.strip() for value in _QUOTED_TEXT_PATTERN.findall(clause) if value.strip()]
    if quoted:
        return quoted[0].rstrip(":：")

    chinese = re.search(
        r"(?:已知存在|已存在|已有|现有|当前存在|真实存在|存在的)(?:的)?\s*"
        r"(?P<field>[\u3400-\u9fffA-Za-z0-9_-]{1,32})",
        clause,
        flags=re.I,
    )
    if chinese:
        return chinese.group("field").rstrip(":：")

    english = re.search(
        r"(?:known\s+existing|existing|already\s+exists?)\s+"
        r"(?P<field>[A-Za-z][A-Za-z0-9 _-]{0,40})",
        clause,
        flags=re.I,
    )
    if english:
        value = re.split(r"\b(?:in|into|from|and|then|filter|field)\b", english.group("field"), 1, flags=re.I)[0]
        return value.strip()
    return "业务字段"


def missing_existing_value_evidence(requirement: str, plan_markdown: str) -> list[str]:
    """Return fields whose existing-value requirement lacks Planner evidence."""

    clauses = requirement_existing_clauses(requirement)
    if not clauses:
        return []
    contracts = parse_existing_value_evidence(plan_markdown)
    missing: list[str] = []
    for clause in clauses:
        if any(_clause_mentions_field(clause, item.field) for item in contracts):
            continue
        hint = _field_hint_from_clause(clause)
        if hint not in missing:
            missing.append(hint)
    return missing


def missing_existing_value_observations(
    requirement: str,
    plan_markdown: str,
    observation_text: str,
) -> list[str]:
    """Require each contracted value to appear in real Planner tool evidence."""

    clauses = requirement_existing_clauses(requirement)
    if not clauses:
        return []
    contracts = parse_existing_value_evidence(plan_markdown)
    compact_observations = re.sub(r"\s+", " ", str(observation_text or ""))
    missing: list[str] = []
    for clause in clauses:
        matching = [item for item in contracts if _clause_mentions_field(clause, item.field)]
        observed = any(
            item.value in str(observation_text or "")
            or re.sub(r"\s+", " ", item.value) in compact_observations
            for item in matching
        )
        if observed:
            continue
        hint = matching[0].field if matching else _field_hint_from_clause(clause)
        if hint not in missing:
            missing.append(hint)
    return missing


def derive_existing_value_evidence(
    requirement: str,
    observation_text: str,
) -> list[ExistingValueEvidence]:
    """Derive field/value provenance from a fresh ARIA table observation.

    This is a deterministic fallback for the narrow case where Planner reached
    the correct list but omitted the canonical ``EXISTING_VALUE`` prose.  It
    never guesses: the field must be required by the current Requirement, a
    matching observed column must exist, and the selected non-empty cell must
    occur literally in the supplied tool evidence.
    """

    clauses = requirement_existing_clauses(requirement)
    observations = str(observation_text or "")
    if not clauses or not observations.strip():
        return []

    lines = observations.splitlines()
    table_starts = [
        index
        for index, line in enumerate(lines)
        if re.match(r'^\s*-\s+table\s*:?\s*$', line)
    ]
    table_blocks = [
        lines[start : (table_starts[index + 1] if index + 1 < len(table_starts) else len(lines))]
        for index, start in enumerate(table_starts)
    ]
    parsed_tables: list[tuple[list[str], list[list[str]]]] = []
    for block in table_blocks:
        headers = [
            (match.group("value") or "").strip()
            for line in block
            if (match := re.match(r'^\s*-\s+columnheader(?:\s+"(?P<value>.*)")?\s*:?\s*$', line))
        ]
        rows: list[list[str]] = []
        current_cells: list[str] | None = None
        for line in block:
            if re.match(r'^\s*-\s+row(?:\s+".*")?\s*:?\s*$', line):
                if current_cells:
                    rows.append(current_cells)
                current_cells = []
                continue
            cell = re.match(r'^\s*-\s+cell(?:\s+"(?P<value>.*)")?\s*:?\s*$', line)
            if cell and current_cells is not None:
                current_cells.append((cell.group("value") or "").strip())
        if current_cells:
            rows.append(current_cells)
        parsed_tables.append((headers, rows))

    table_pairs: list[tuple[list[str], list[list[str]]]] = []
    for index, (headers, rows) in enumerate(parsed_tables):
        if headers and rows:
            table_pairs.append((headers, rows))
        if headers and not rows and index + 1 < len(parsed_tables):
            next_headers, next_rows = parsed_tables[index + 1]
            if not next_headers and next_rows:
                table_pairs.append((headers, next_rows))

    evidence_hash = hashlib.sha256(observations.encode("utf-8", errors="replace")).hexdigest()[:16]
    derived: list[ExistingValueEvidence] = []
    for clause in clauses:
        field = _field_hint_from_clause(clause)
        match: tuple[str, str] | None = None
        for headers, rows in table_pairs:
            indexes = [index for index, header in enumerate(headers) if labels_match(header, field)]
            if len(indexes) != 1:
                continue
            index = indexes[0]
            for cells in rows:
                if len(cells) != len(headers) or index >= len(cells):
                    continue
                value = cells[index].strip()
                if is_concrete_business_value(value) and value in observations:
                    match = (headers[index] or field, value)
                    break
            if match:
                break
        if not match:
            continue
        observed_field, value = match
        derived.append(
            ExistingValueEvidence(
                field=observed_field,
                value=value,
                source=f'fresh observed table column "{observed_field}"',
                evidence=f"planner-observation-sha256:{evidence_hash}",
            )
        )
    return derived


def append_derived_existing_value_evidence(
    requirement: str,
    plan_markdown: str,
    observation_text: str,
) -> tuple[str, list[ExistingValueEvidence]]:
    existing = parse_existing_value_evidence(plan_markdown)
    derived = [
        item
        for item in derive_existing_value_evidence(requirement, observation_text)
        if not any(labels_match(item.field, prior.field) for prior in existing)
    ]
    if not derived:
        return plan_markdown, []
    lines = [
        f'EXISTING_VALUE field="{item.field}"; value="{item.value}"; '
        f'source="{item.source}"; evidence="{item.evidence}"'
        for item in derived
    ]
    suffix = "\n\n## Deterministic Existing-Value Evidence\n" + "\n".join(lines)
    return str(plan_markdown or "").rstrip() + suffix, derived
