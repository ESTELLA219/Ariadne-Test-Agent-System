from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from agent.action_codegen import HELPER_IMPORTS
from agent.mcp_client import resolve_npx_command
from agent.platform_source import (
    HELPER_MODULE_EXPORTS,
    PLATFORM_SOURCE_MARKER,
    is_platform_self_contained_source,
    to_platform_playwright_source,
)


class PlatformPlaywrightSourceTests(unittest.TestCase):
    def test_platform_bundle_covers_every_generated_helper_import(self) -> None:
        bundled_exports = {
            export_name
            for _module_name, export_names in HELPER_MODULE_EXPORTS
            for export_name in export_names
        }

        self.assertEqual(set(), set(HELPER_IMPORTS) - bundled_exports)

    def test_platform_bundle_declares_every_cross_helper_dependency(self) -> None:
        root = Path(__file__).resolve().parents[1]
        module_order = {
            ("searchLocator" if module_name == "search" else module_name): index
            for index, (module_name, _exports) in enumerate(HELPER_MODULE_EXPORTS)
        }
        dependency_pattern = re.compile(r"from\s+['\"]\./(?P<module>[^'\"]+)['\"]")

        for configured_name, _exports in HELPER_MODULE_EXPORTS:
            module_name = "searchLocator" if configured_name == "search" else configured_name
            source = (root / "tests" / "helpers" / f"{module_name}.ts").read_text(encoding="utf-8")
            for match in dependency_pattern.finditer(source):
                dependency = match.group("module")
                self.assertIn(
                    dependency,
                    module_order,
                    f"{module_name}.ts imports {dependency}.ts, but the platform bundle omits that helper module",
                )

    def test_bundles_internal_helpers_into_one_platform_source(self) -> None:
        internal = """import { test, expect } from '@playwright/test';
import {
  addTodo,
  expectTodoCount,
  dismissObstructiveOverlays,
  observePageWarnings,
  searchAndSelectResult,
} from '../helpers';

test('todo', async ({ page }) => {
  await dismissObstructiveOverlays(page);
  await addTodo(page, 'ship integration');
  await expectTodoCount(page, 1);
});
"""

        source = to_platform_playwright_source(internal)

        self.assertIn(PLATFORM_SOURCE_MARKER, source)
        self.assertIn("// <platform-case-body>", source)
        self.assertIn("function addTodo", source)
        self.assertIn("function dismissObstructiveOverlays", source)
        self.assertIn("function observePageWarnings", source)
        self.assertIn("function searchAndSelectResult", source)
        self.assertIn("pagesBeforeClick", source)
        self.assertIn("function waitForNavigationOutcome", source)
        self.assertIn("function newestPageSince", source)
        self.assertIn("function ensureExecutionContext", source)
        self.assertIn("test('todo'", source)
        self.assertNotIn("from '../helpers'", source)
        self.assertNotIn("node:fs/promises", source)
        self.assertIn("from 'node:fs'", source)
        self.assertNotIn("process.env.TEST_USERNAME", source)
        self.assertNotIn("process.env.TEST_PASSWORD", source)
        self.assertNotIn("process.env.TEST_PHONE", source)
        self.assertNotRegex(source, r"\bfrom\s*['\"]\.{1,2}/")
        self.assertTrue(is_platform_self_contained_source(source))

    def test_bundles_and_executes_pagination_and_negative_assertion_helpers(self) -> None:
        internal = """import { test } from '@playwright/test';
import { clickPaginationPage, expectPageOrPanelNotContains } from '../helpers';
test('platform pagination helpers', async ({ page }) => {
  await page.setContent(`
    <nav class="el-pagination" aria-label="pagination">
      <button aria-label="第 1 页" aria-current="page">1</button>
      <button aria-label="第 2 页">2</button>
    </nav>
    <script>
      for (const button of document.querySelectorAll('button')) {
        button.addEventListener('click', () => {
          document.querySelector('[aria-current="page"]')?.removeAttribute('aria-current');
          button.setAttribute('aria-current', 'page');
        });
      }
    </script>
  `);
  await clickPaginationPage(page, 2, { timeout: 1000 });
  await expectPageOrPanelNotContains(page, ['Blocking error'], { timeout: 200 });
});
"""
        source = to_platform_playwright_source(internal)
        root = Path(__file__).resolve().parents[1]
        generated_dir = root / "tests" / "generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        spec_path = generated_dir / f"__platform_pagination_{os.getpid()}.spec.ts"
        spec_path.write_text(source + "\n", encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                completed = subprocess.run(
                    [
                        resolve_npx_command(),
                        "playwright",
                        "test",
                        "--config",
                        str(root / "playwright.config.ts"),
                        spec_path.name,
                        "--reporter=line",
                        "--output",
                        output_dir,
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
        finally:
            spec_path.unlink(missing_ok=True)

        self.assertIn("clickPaginationPage", source)
        self.assertIn("expectPageOrPanelNotContains", source)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)

    def test_rejects_stale_self_contained_source_with_undefined_helper(self) -> None:
        stale = """// Agent platform self-contained bundle
import { test } from '@playwright/test';
test('stale bundle', async ({ page }) => {
  await clickPaginationPage(page, 2);
});
"""

        with self.assertRaisesRegex(ValueError, "clickPaginationPage"):
            to_platform_playwright_source(stale)

    def test_keeps_an_already_self_contained_spec_compact(self) -> None:
        source = "import { test } from '@playwright/test';\ntest('ok', async () => {});"
        self.assertEqual(source, to_platform_playwright_source(source))

    def test_converts_agent_runtime_env_to_platform_owned_placeholders(self) -> None:
        source = """import { test } from '@playwright/test';
test('login', async ({ page }) => {
  await page.goto(process.env.TEST_BASE_URL || 'http://agent-default.invalid');
  await page.getByLabel('username').fill(process.env.TEST_USERNAME || '');
  await page.getByLabel('password').fill(process.env.TEST_PASSWORD || '');
});
"""

        converted = to_platform_playwright_source(source)

        self.assertIn("'{{baseUrl}}'", converted)
        self.assertIn("'{{username}}'", converted)
        self.assertIn("'{{password}}'", converted)
        self.assertNotIn("process.env.TEST_BASE_URL", converted)
        self.assertNotIn("process.env.TEST_USERNAME", converted)
        self.assertNotIn("process.env.TEST_PASSWORD", converted)

    def test_embeds_fixed_captcha_and_removes_helper_runtime_dependency(self) -> None:
        internal = """import { test } from '@playwright/test';
import { loginWithFields } from '../helpers';
test('captcha login', async ({ page }) => {
  await loginWithFields(page, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
    captcha: process.env.TEST_CAPTCHA || '',
  });
});
"""

        source = to_platform_playwright_source(
            internal,
            runtime_values={"TEST_CAPTCHA": "fixed-1"},
        )

        self.assertIn('captcha: "fixed-1"', source)
        self.assertNotIn("process.env.TEST_CAPTCHA", source)
        self.assertNotIn("process.env.TEST_SMS_CODE", source)
        self.assertNotIn("process.env.TEST_OTP", source)
        self.assertNotIn("process.env.TEST_MFA_CODE", source)
        self.assertEqual(
            source,
            to_platform_playwright_source(
                source,
                runtime_values={"TEST_CAPTCHA": "fixed-1"},
            ),
        )

    def test_rejects_missing_fixed_captcha_value(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires TEST_CAPTCHA"):
            to_platform_playwright_source(
                "import { test } from '@playwright/test';\n"
                "test('captcha', async () => { console.log(process.env.TEST_CAPTCHA); });"
            )

    def test_rejects_platform_unsupported_runtime_variable(self) -> None:
        with self.assertRaisesRegex(ValueError, "TEST_SMS_CODE"):
            to_platform_playwright_source(
                "import { test } from '@playwright/test';\n"
                "test('sms', async () => { console.log(process.env.TEST_SMS_CODE); });"
            )

    def test_converts_bracket_notation_runtime_references(self) -> None:
        converted = to_platform_playwright_source(
            "import { test } from '@playwright/test';\n"
            "test('brackets', async ({ page }) => { "
            "await page.goto(process.env['TEST_BASE_URL']!); "
            "console.log(process.env[\"TEST_USERNAME\"], process.env['TEST_PASSWORD']); "
            "});"
        )

        self.assertIn("'{{baseUrl}}'", converted)
        self.assertIn("'{{username}}'", converted)
        self.assertIn("'{{password}}'", converted)
        self.assertNotIn("process.env[", converted)

    def test_rejects_other_relative_dependencies(self) -> None:
        with self.assertRaisesRegex(ValueError, "relative module imports"):
            to_platform_playwright_source(
                "import { test } from '@playwright/test';\n"
                "import { helper } from './custom-helper';\n"
                "test('bad', async () => helper());"
            )

    def test_rejects_custom_relative_dependency_even_with_helper_import(self) -> None:
        with self.assertRaisesRegex(ValueError, "custom-helper"):
            to_platform_playwright_source(
                "import { test } from '@playwright/test';\n"
                "import { loginWithFields } from '../helpers';\n"
                "import { helper } from './custom-helper';\n"
                "test('bad', async () => helper(loginWithFields));"
            )

    def test_bundled_source_loads_through_playwright_typescript_discovery(self) -> None:
        internal = """import { test } from '@playwright/test';
import { loginWithFields, takeEvidenceScreenshot } from '../helpers';
test('bundle syntax', async ({ page }) => {
  await loginWithFields(page, { username: process.env.TEST_USERNAME || '', password: process.env.TEST_PASSWORD || '' });
  await takeEvidenceScreenshot(page, 'bundle-syntax');
});
"""
        source = to_platform_playwright_source(internal)
        root = Path(__file__).resolve().parents[1]
        generated_dir = root / "tests" / "generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        spec_path = generated_dir / f"__platform_bundle_{os.getpid()}.spec.ts"
        spec_path.write_text(source + "\n", encoding="utf-8")
        try:
            completed = subprocess.run(
                [
                    resolve_npx_command(),
                    "playwright",
                    "test",
                    "--config",
                    str(root / "playwright.config.ts"),
                    spec_path.name,
                    "--list",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        finally:
            spec_path.unlink(missing_ok=True)

        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)

    def test_bundled_execution_context_runs_with_exported_dependencies(self) -> None:
        internal = """import { test, expect } from '@playwright/test';
import { ensureExecutionContext } from '../helpers';
test('bundled execution context', async ({ page }) => {
  await page.setContent('<main><label for="q">Catalog keyword</label><input id="q" name="query" /></main>');
  const activePage = await ensureExecutionContext(page, {
    action: 'search',
    searchLabel: 'Catalog keyword',
    timeout: 1500,
  });
  await expect(activePage.getByLabel('Catalog keyword')).toBeVisible();
});
"""
        source = to_platform_playwright_source(internal)
        root = Path(__file__).resolve().parents[1]
        generated_dir = root / "tests" / "generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        spec_path = generated_dir / f"__platform_execution_context_{os.getpid()}.spec.ts"
        spec_path.write_text(source + "\n", encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                completed = subprocess.run(
                    [
                        resolve_npx_command(),
                        "playwright",
                        "test",
                        "--config",
                        str(root / "playwright.config.ts"),
                        spec_path.name,
                        "--reporter=line",
                        "--output",
                        output_dir,
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
        finally:
            spec_path.unlink(missing_ok=True)

        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)

    def test_bundled_display_text_dependency_executes_in_single_file(self) -> None:
        internal = """import { test, expect } from '@playwright/test';
import { clickMenuItem } from '../helpers';
test('bundled display text', async ({ page }) => {
  await page.setContent('<button role="menuitem" id="entry">投 诉 建 议</button><script>document.querySelector("#entry").addEventListener("click", () => document.body.dataset.clicked = "yes")</script>');
  await clickMenuItem(page, '投诉建议', 1000);
  await expect(page.locator('body')).toHaveAttribute('data-clicked', 'yes');
});
"""
        source = to_platform_playwright_source(internal)
        root = Path(__file__).resolve().parents[1]
        generated_dir = root / "tests" / "generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        spec_path = generated_dir / f"__platform_display_text_{os.getpid()}.spec.ts"
        spec_path.write_text(source + "\n", encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                completed = subprocess.run(
                    [
                        resolve_npx_command(),
                        "playwright",
                        "test",
                        "--config",
                        str(root / "playwright.config.ts"),
                        spec_path.name,
                        "--reporter=line",
                        "--output",
                        output_dir,
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
        finally:
            spec_path.unlink(missing_ok=True)

        self.assertIn("function displayTextExactPattern", source)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
