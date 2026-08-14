from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from agent.platform_source import to_platform_playwright_source

class PlatformSourceContractIntegrationTests(unittest.TestCase):
    def test_bundle_is_accepted_by_unchanged_platform_validator(self) -> None:
        agent_root = Path(__file__).resolve().parents[1]
        platform_root = agent_root.parent / "agentic-test-platform"
        node = shutil.which("node")
        tsx = platform_root / "node_modules" / "tsx" / "dist" / "cli.mjs"
        playwright = platform_root / "node_modules" / "@playwright" / "test" / "cli.js"
        validator = platform_root / "src" / "application" / "workspace" / "playwright-source-validation.ts"
        if not node or not tsx.is_file() or not playwright.is_file() or not validator.is_file():
            self.skipTest("Sibling agentic-test-platform dependencies are not available.")

        source = to_platform_playwright_source(
            """import { test } from '@playwright/test';
import { loginWithFields, takeEvidenceScreenshot } from '../helpers';
test('platform contract', async ({ page }) => {
  await page.goto(process.env.TEST_BASE_URL!);
  await loginWithFields(page, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
    captcha: process.env.TEST_CAPTCHA || '',
  });
  await takeEvidenceScreenshot(page, 'contract');
});
""",
            runtime_values={"TEST_CAPTCHA": "fixed-1"},
        )
        eval_source = (
            "import { readFileSync, writeFileSync } from 'node:fs';"
            "import { validatePlaywrightSpecSource } from './src/application/workspace/playwright-source-validation.ts';"
            "import { replacePlaywrightPlaceholders } from './src/application/workspace/playwright-case-run-workspace.ts';"
            "const input=readFileSync(process.argv[1],'utf8');"
            "const validation=validatePlaywrightSpecSource(input);"
            "const replacement=replacePlaywrightPlaceholders(input,{baseUrl:'https://target.example',username:'platform-user',password:'platform-secret'});"
            "writeFileSync(process.argv[2],replacement.source,'utf8');"
            "console.log(JSON.stringify({validation,usedVariables:replacement.usedVariables}));"
        )
        with tempfile.TemporaryDirectory(prefix="agent-platform-contract-") as temp_dir:
            temp_root = Path(temp_dir)
            source_path = temp_root / "source.spec.ts"
            resolved_path = temp_root / "resolved.spec.ts"
            config_path = temp_root / "playwright.config.cjs"
            source_path.write_text(source, encoding="utf-8")
            config_path.write_text(
                f"module.exports = {{ testDir: {json.dumps(str(temp_root))}, workers: 1 }};\n",
                encoding="utf-8",
            )
            completed = subprocess.run(
                [node, str(tsx), "--eval", eval_source, str(source_path), str(resolved_path)],
                cwd=platform_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            discovery = subprocess.run(
                [
                    node,
                    str(playwright),
                    "test",
                    resolved_path.name,
                    "--config",
                    str(config_path),
                    "--list",
                    "--workers=1",
                ],
                cwd=platform_root,
                env={
                    **os.environ,
                    "NODE_PATH": os.pathsep.join(
                        value
                        for value in (
                            str(platform_root / "node_modules"),
                            os.environ.get("NODE_PATH", ""),
                        )
                        if value
                    ),
                },
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            resolved_source = resolved_path.read_text(encoding="utf-8")

        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        last_line = next((line for line in reversed(completed.stdout.splitlines()) if line.strip()), "{}")
        self.assertEqual(
            {
                "validation": {"ok": True},
                "usedVariables": ["baseUrl", "password", "username"],
            },
            json.loads(last_line),
        )
        self.assertEqual(0, discovery.returncode, discovery.stdout + discovery.stderr)
        self.assertIn("platform contract", discovery.stdout)
        self.assertNotIn("from '../helpers'", resolved_source)
        self.assertNotIn("{{baseUrl}}", resolved_source)
        self.assertNotIn("{{username}}", resolved_source)
        self.assertNotIn("{{password}}", resolved_source)
        self.assertNotIn("process.env.TEST_CAPTCHA", resolved_source)

    def test_self_contained_bundle_executes_through_unchanged_platform_runner(self) -> None:
        agent_root = Path(__file__).resolve().parents[1]
        platform_root = agent_root.parent / "agentic-test-platform"
        node = shutil.which("node")
        tsx = platform_root / "node_modules" / "tsx" / "dist" / "cli.mjs"
        playwright = platform_root / "node_modules" / "@playwright" / "test" / "cli.js"
        if not node or not tsx.is_file() or not playwright.is_file():
            self.skipTest("Sibling agentic-test-platform runtime dependencies are not available.")

        source = to_platform_playwright_source(
            """import { test, expect } from '@playwright/test';
import { loginWithFields, observePageWarnings, searchAndSelectResult } from '../helpers';
test('platform self-contained login', async ({ page }) => {
  await page.setContent(`
    <main id="login-form">
      <label>Username <input placeholder="Username" /></label>
      <label>Password <input type="password" placeholder="Password" /></label>
      <label>Captcha <input placeholder="Captcha" /></label>
      <button onclick="document.querySelector('#login-form')?.remove(); document.body.insertAdjacentHTML('beforeend', '<h1>Dashboard</h1>')">Login</button>
    </main>
  `);
  await loginWithFields(page, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
    captcha: process.env.TEST_CAPTCHA || '',
  });
  await expect(page.getByText('Dashboard')).toBeVisible();

  await page.setContent(`
    <div role="alert">服务异常：推荐区域加载失败</div>
    <input role="searchbox" aria-label="搜索" />
    <div id="results" hidden>
      <a id="entry" href="#selected" style="cursor:pointer">乡村文旅</a>
    </div>
    <script>
      document.querySelector('input')?.addEventListener('input', () => {
        document.querySelector('#results').hidden = false;
      });
    </script>
  `);
  const warnings = await observePageWarnings(page);
  expect(warnings).toContain('页面出现非阻断性提示“服务异常”');
  expect(warnings).toContain('页面出现非阻断性提示“加载失败”');
  const activePage = await searchAndSelectResult(page, {
    label: '搜索',
    value: '乡村文旅',
    resultText: '乡村文旅',
  });
  await expect(activePage).toHaveURL(/#selected$/);
});
""",
            runtime_values={"TEST_CAPTCHA": "fixed-1"},
        )
        eval_source = (
            "import { readFileSync } from 'node:fs';"
            "import { PlaywrightTestCaseRunExecutor } from './src/application/workspace/playwright-test-executor.ts';"
            "const executor=new PlaywrightTestCaseRunExecutor({displayChecker:()=>true});"
            "const result=executor.execute({runId:process.argv[2],projectId:'project-1',caseId:'case-1',caseVersionId:'version-1',environmentId:'env-1',accountId:'account-1',authMode:'platform_managed',caseType:'playwright-ui',baseUrl:'https://target.example',sourceContent:readFileSync(process.argv[1],'utf8'),platformHeaders:{},placeholderVariables:{baseUrl:'https://target.example',username:'platform-user',password:'platform-secret'},placeholderMetadata:['username','password'],redactionValues:['platform-user','platform-secret']});"
            "console.log(JSON.stringify({status:result.status,token:result.runtimeErrorReasonToken,exitCode:result.exitCode,summary:result.summary,logs:result.logs}));"
        )
        run_id = f"agent-contract-{os.getpid()}"
        run_root = platform_root / ".tmp" / "case-runs" / run_id
        with tempfile.TemporaryDirectory(prefix="agent-platform-runner-contract-") as temp_dir:
            source_path = Path(temp_dir) / "source.spec.ts"
            source_path.write_text(source, encoding="utf-8")
            try:
                completed = subprocess.run(
                    [node, str(tsx), "--eval", eval_source, str(source_path), run_id],
                    cwd=platform_root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                    check=False,
                )
            finally:
                shutil.rmtree(run_root, ignore_errors=True)

        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        last_line = next((line for line in reversed(completed.stdout.splitlines()) if line.strip()), "{}")
        result = json.loads(last_line)
        self.assertEqual("passed", result["status"], result.get("logs", ""))
        self.assertIsNone(result["token"], result.get("logs", ""))
        self.assertEqual(0, result["exitCode"], result.get("logs", ""))
        self.assertEqual("Playwright run passed.", result["summary"])
        self.assertNotIn("platform-secret", completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
