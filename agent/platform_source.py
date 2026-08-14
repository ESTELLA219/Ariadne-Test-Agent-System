"""Convert Agent-internal Playwright specs into the platform's single-file format.

The Agent runner intentionally shares TypeScript helpers from ``tests/helpers``.
The external platform, however, persists exactly one self-contained ``.spec.ts``
and rejects relative imports.  This module deterministically embeds the same
verified helper implementation before source is written back to the platform.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
HELPERS_DIR = PROJECT_ROOT / "tests" / "helpers"
PLATFORM_SOURCE_MARKER = "Agent platform self-contained bundle"
PLATFORM_CASE_BODY_START_MARKER = "// <platform-case-body>"

# Dependency order matters: later helper modules may use bindings exported by
# earlier ones.  Each module is wrapped in an IIFE so private names such as
# ``delay`` do not collide across the original TypeScript modules.
HELPER_MODULE_EXPORTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "diagnostics",
        ("STRUCTURED_FAILURE_PREFIX", "StructuredRunnerError", "throwStructuredFailure"),
    ),
    ("locator", ("firstVisible", "escapeRegExp", "resolveLocator")),
    (
        "textMatching",
        (
            "normalizeDisplayText",
            "displayTextExactPattern",
            "displayTextContainsPattern",
            "displayTextIncludes",
        ),
    ),
    (
        "runContext",
        (
            "beginRunContextEvidenceWindow",
            "captureOrderNumber",
            "createRunContext",
            "requireRunContextValue",
            "setRunContextValue",
            "snapshotRunContext",
        ),
    ),
    ("overlay", ("dismissObstructiveOverlays",)),
    ("login", ("loginWithFields", "detectVisibleLoginBlocker")),
    ("menu", ("clickMenuItem", "expandSidebarGroup", "clickSidebarItem")),
    ("table", ("clickTableRowAction",)),
    ("modal", ("expectModalOpen", "closeModal", "expectModalClosed")),
    (
        "evidence",
        (
            "ACTIVE_PAGE_CONTEXT_PREFIX",
            "captureActivePageFailureEvidence",
            "takeEvidenceScreenshot",
        ),
    ),
    ("todo", ("addTodo", "completeTodo", "expectTodoCount")),
    ("pageWarnings", ("observePageWarnings",)),
    ("interaction", ("clickTextAndMaybeSwitchPage", "expectActionCompleted")),
    ("content", ("expectPageOrPanelContains", "expectPageOrPanelNotContains")),
    ("pagination", ("clickPaginationPage",)),
    ("detail", ("returnFromDetail",)),
    ("richText", ("fillRichTextEditor",)),
    ("select", ("selectOptionByLabel",)),
    ("search", ("searchByLabel", "findStableSearchField")),
    ("searchSelection", ("searchAndSelectResult",)),
    ("executionContext", ("ensureExecutionContext",)),
)

_RELATIVE_HELPER_IMPORT = re.compile(
    r"\bfrom\s*['\"]\.\./helpers(?:/index)?['\"]|\bfrom\s*['\"]\./helpers(?:/index)?['\"]"
)
_RELATIVE_HELPER_IMPORT_BLOCK = re.compile(
    r"\bimport\s*\{(?P<body>[^}]*)\}\s*"
    r"from\s*['\"](?:\.\./|\./)helpers(?:/index)?['\"]\s*;?",
    flags=re.MULTILINE,
)
_ANY_RELATIVE_IMPORT = re.compile(r"\bfrom\s*['\"]\.{1,2}/")
_RELATIVE_IMPORT_SPECIFIER = re.compile(r"\bfrom\s*['\"](?P<path>\.{1,2}/[^'\"]+)['\"]")
_ALLOWED_INTERNAL_HELPER_IMPORTS = {
    "../helpers",
    "../helpers/index",
    "./helpers",
    "./helpers/index",
}
_PLATFORM_ENV_PLACEHOLDERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bprocess\.env\.TEST_BASE_URL\b"), "'{{baseUrl}}'"),
    (re.compile(r"\bprocess\.env\[['\"]TEST_BASE_URL['\"]\]"), "'{{baseUrl}}'"),
    (re.compile(r"\bprocess\.env\.TEST_USERNAME\b"), "'{{username}}'"),
    (re.compile(r"\bprocess\.env\[['\"]TEST_USERNAME['\"]\]"), "'{{username}}'"),
    (re.compile(r"\bprocess\.env\.TEST_PASSWORD\b"), "'{{password}}'"),
    (re.compile(r"\bprocess\.env\[['\"]TEST_PASSWORD['\"]\]"), "'{{password}}'"),
)
_PLATFORM_TEST_ENV_REFERENCE = re.compile(
    r"\bprocess\.env\.(?P<dot>TEST_[A-Z0-9_]+)\b"
    r"|\bprocess\.env\[['\"](?P<bracket>TEST_[A-Z0-9_]+)['\"]\]"
)
_HELPER_OPTIONAL_RUNTIME_DEFAULTS = (
    "TEST_CAPTCHA",
    "TEST_SMS_CODE",
    "TEST_OTP",
    "TEST_MFA_CODE",
)
_EXPORT_DECLARATION = re.compile(
    r"^(?P<indent>\s*)export\s+(?=(?:async\s+)?function\b|(?:const|let|class|type|interface)\b)",
    flags=re.MULTILINE,
)


def _without_imports(source: str) -> str:
    """Remove complete TypeScript import declarations, including multiline ones."""
    output: list[str] = []
    collecting = False
    current: list[str] = []

    for line in source.splitlines():
        if not collecting and line.lstrip().startswith("import "):
            collecting = True
            current = [line]
            if ";" in line:
                collecting = False
                current = []
            continue
        if collecting:
            current.append(line)
            if ";" in line:
                collecting = False
                current = []
            continue
        output.append(line)

    if collecting:
        raise ValueError("Playwright source contains an unterminated import declaration.")
    return "\n".join(output).strip()


def _validate_internal_helper_imports(source: str) -> None:
    """Fail before writeback when a generated helper is absent from the bundle.

    Local Runner resolves ``../helpers`` from the repository, while the
    unchanged platform executes one inlined file.  Keeping this check at the
    conversion boundary prevents a Local PASS from becoming a platform-only
    ``ReferenceError`` after imports are stripped.
    """

    imported: set[str] = set()
    for match in _RELATIVE_HELPER_IMPORT_BLOCK.finditer(source or ""):
        for raw_name in match.group("body").split(","):
            name = re.sub(r"\s+as\s+.+$", "", raw_name.strip(), flags=re.I)
            name = re.sub(r"^type\s+", "", name, flags=re.I).strip()
            if re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                imported.add(name)
    bundled = {
        export_name
        for _module_name, export_names in HELPER_MODULE_EXPORTS
        for export_name in export_names
    }
    missing = sorted(imported - bundled)
    if missing:
        raise ValueError(
            "Platform self-contained helper bundle is missing imported bindings: "
            + ", ".join(missing)
        )


def _validate_self_contained_helper_bindings(source: str) -> None:
    bundled = {
        export_name
        for _module_name, export_names in HELPER_MODULE_EXPORTS
        for export_name in export_names
    }
    missing: list[str] = []
    for name in sorted(bundled):
        if not re.search(rf"\b{re.escape(name)}\s*\(", source):
            continue
        declared = bool(
            re.search(rf"\b(?:async\s+)?function\s+{re.escape(name)}\s*\(", source)
            or re.search(rf"\b(?:const|let|var|class)\s+{re.escape(name)}\b", source)
            or re.search(
                rf"\bconst\s*\{{[^}}]*\b{re.escape(name)}\b[^}}]*\}}\s*=",
                source,
                flags=re.S,
            )
        )
        if not declared:
            missing.append(name)
    if missing:
        raise ValueError(
            "Platform self-contained source calls helper bindings that are not defined: "
            + ", ".join(missing)
        )


def _env_reference_patterns(name: str) -> tuple[re.Pattern[str], ...]:
    escaped = re.escape(name)
    return (
        re.compile(rf"\bprocess\.env\.{escaped}\b"),
        re.compile(rf"\bprocess\.env\[['\"]{escaped}['\"]\]"),
    )


def _replace_env_reference(source: str, name: str, replacement: str) -> str:
    transformed = source
    for pattern in _env_reference_patterns(name):
        transformed = pattern.sub(replacement, transformed)
    return transformed


def _typescript_string_literal(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _runtime_value(runtime_values: Mapping[str, str] | None, name: str) -> str:
    if runtime_values is None:
        return ""
    return str(runtime_values.get(name) or "")


def _platform_test_body(
    source: str,
    runtime_values: Mapping[str, str] | None,
) -> str:
    """Convert Agent runtime references to values the unchanged platform can execute."""
    transformed = _use_platform_runtime_placeholders(source)
    captcha = _runtime_value(runtime_values, "TEST_CAPTCHA")
    if any(pattern.search(transformed) for pattern in _env_reference_patterns("TEST_CAPTCHA")):
        if not captcha:
            raise ValueError(
                "Platform Playwright source requires TEST_CAPTCHA, but this run did not resolve a fixed captcha value."
            )
        transformed = _replace_env_reference(
            transformed,
            "TEST_CAPTCHA",
            _typescript_string_literal(captcha),
        )

    unsupported = sorted(
        {
            str(match.group("dot") or match.group("bracket") or "")
            for match in _PLATFORM_TEST_ENV_REFERENCE.finditer(transformed)
            if str(match.group("dot") or match.group("bracket") or "")
        }
    )
    if unsupported:
        raise ValueError(
            "Platform Playwright source still depends on unsupported Agent runtime variables: "
            + ", ".join(unsupported)
            + ". The unchanged platform only injects baseUrl, username, and password; "
            "use explicit non-secret test values or extend the platform contract before delivery."
        )
    return transformed


def _helper_module_bundle(
    module_name: str,
    exports: tuple[str, ...],
    *,
    runtime_values: Mapping[str, str] | None = None,
) -> str:
    if module_name == "search":
        module_name = "searchLocator"
    path = HELPERS_DIR / f"{module_name}.ts"
    if not path.is_file():
        raise RuntimeError(f"Platform source helper module is missing: {path}")

    body = _without_imports(path.read_text(encoding="utf-8"))
    body = _EXPORT_DECLARATION.sub(r"\g<indent>", body)
    body = _replace_env_reference(body, "TEST_USERNAME", "'{{username}}'")
    body = _replace_env_reference(body, "TEST_PASSWORD", "'{{password}}'")
    body = _replace_env_reference(body, "TEST_PHONE", "'{{username}}'")
    body = _replace_env_reference(body, "TEST_AUTH_STRATEGY", "'password_login'")
    for name in _HELPER_OPTIONAL_RUNTIME_DEFAULTS:
        replacement = "undefined"
        if name == "TEST_CAPTCHA":
            captcha = _runtime_value(runtime_values, name)
            if captcha:
                replacement = _typescript_string_literal(captcha)
        body = _replace_env_reference(body, name, replacement)
    indented = "\n".join(f"  {line}" if line else "" for line in body.splitlines())
    export_list = ", ".join(exports)
    return (
        f"const {{ {export_list} }} = (() => {{\n"
        f"{indented}\n\n"
        f"  return {{ {export_list} }};\n"
        "})();"
    )


def is_platform_self_contained_source(source: str) -> bool:
    return PLATFORM_SOURCE_MARKER in source and not _ANY_RELATIVE_IMPORT.search(source)


def _use_platform_runtime_placeholders(source: str) -> str:
    """Move the three platform-owned UI runtime values out of Agent env vars.

    The platform replaces placeholders inside the transient run workspace and
    redacts their resolved values from logs and reports.  Leaving
    ``process.env.TEST_*`` in the saved version would bypass that contract
    because the platform deliberately starts Playwright with an empty env.
    """
    transformed = source
    for pattern, placeholder in _PLATFORM_ENV_PLACEHOLDERS:
        transformed = pattern.sub(placeholder, transformed)
    return transformed


def to_platform_playwright_source(
    source: str,
    *,
    runtime_values: Mapping[str, str] | None = None,
) -> str:
    """Return one platform-compatible self-contained Playwright Test source file.

    The unchanged platform owns only ``baseUrl``, ``username``, and ``password``
    placeholders. A fixed test captcha may be embedded from the in-memory
    runtime context; any other unresolved ``TEST_*`` dependency is rejected so
    the Agent never saves a version that can pass only on the Agent computer.
    """
    if not source.strip():
        raise ValueError("Generated Playwright source must be non-empty.")

    if is_platform_self_contained_source(source):
        converted = _platform_test_body(source.strip(), runtime_values)
        _validate_self_contained_helper_bindings(converted)
        return converted

    _validate_internal_helper_imports(source)

    unsupported_relative_imports = {
        match.group("path")
        for match in _RELATIVE_IMPORT_SPECIFIER.finditer(source)
        if match.group("path") not in _ALLOWED_INTERNAL_HELPER_IMPORTS
    }
    if unsupported_relative_imports:
        raise ValueError(
            "Platform Playwright source cannot contain relative module imports: "
            + ", ".join(sorted(unsupported_relative_imports))
        )

    if not _RELATIVE_HELPER_IMPORT.search(source):
        if _ANY_RELATIVE_IMPORT.search(source):
            raise ValueError("Platform Playwright source cannot contain relative module imports.")
        return _platform_test_body(source.strip(), runtime_values)

    test_body = _without_imports(_platform_test_body(source, runtime_values))
    helper_modules = "\n\n".join(
        _helper_module_bundle(
            module_name,
            exports,
            runtime_values=runtime_values,
        )
        for module_name, exports in HELPER_MODULE_EXPORTS
    )
    bundled = f"""// {PLATFORM_SOURCE_MARKER}. Generated deterministically; do not split into helper files.
import {{ test, expect, type Frame, type Locator, type Page, type Response, type TestInfo }} from '@playwright/test';
import {{ promises as fsPromises }} from 'node:fs';
import path from 'node:path';

const {{ mkdir, writeFile }} = fsPromises;

{helper_modules}

{PLATFORM_CASE_BODY_START_MARKER}
{test_body}
""".strip()

    if _ANY_RELATIVE_IMPORT.search(bundled):
        raise RuntimeError("Platform source bundling left an unsupported relative import.")
    _validate_self_contained_helper_bindings(bundled)
    return bundled
