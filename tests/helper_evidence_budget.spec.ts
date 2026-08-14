import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';

import { captureActivePageFailureEvidence, takeEvidenceScreenshot } from './helpers/evidence';

test('failure evidence is captured from the active second page', async ({ page }, testInfo) => {
  await page.setContent('<main>fixture page</main>');
  const activePage = await page.context().newPage();
  await activePage.route('https://travel.example.test/**', async (route) => {
    await route.fulfill({
      contentType: 'text/html',
      body: '<title>Rural Travel Unified Orders</title><main>All Orders Business Marker</main>',
    });
  });
  await activePage.goto('https://travel.example.test/unified-order');

  const context = await captureActivePageFailureEvidence(
    activePage,
    testInfo,
    new Error('simulated assertion failure'),
  );

  expect(context.current_url).toBe('https://travel.example.test/unified-order');
  expect(context.page_index).toBe(1);
  expect(context.page_count).toBe(2);
  expect(context.screenshot_path).toContain('active-page-failure.png');
  const snapshot = await readFile(context.page_snapshot_path, 'utf-8');
  expect(snapshot).toContain('https://travel.example.test/unified-order');
  expect(snapshot).toContain('All Orders Business Marker');
});

test('optional evidence is skipped when the test budget is nearly exhausted', async () => {
  test.setTimeout(5000);
  const outputDir = await mkdtemp(path.join(os.tmpdir(), 'evidence-helper-budget-'));
  const previousOutputDir = process.env.PLAYWRIGHT_EVIDENCE_DIR;
  const previousReserve = process.env.PLAYWRIGHT_EVIDENCE_COMPLETION_RESERVE_MS;
  process.env.PLAYWRIGHT_EVIDENCE_DIR = outputDir;
  process.env.PLAYWRIGHT_EVIDENCE_COMPLETION_RESERVE_MS = '15000';
  (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs = Date.now() + 5000;
  let screenshotCalls = 0;

  try {
    await takeEvidenceScreenshot(
      {
        async screenshot() {
          screenshotCalls += 1;
          throw new Error('screenshot should not start');
        },
      } as never,
      'insufficient-budget',
    );

    expect(screenshotCalls).toBe(0);
  } finally {
    restoreEnv('PLAYWRIGHT_EVIDENCE_DIR', previousOutputDir);
    restoreEnv('PLAYWRIGHT_EVIDENCE_COMPLETION_RESERVE_MS', previousReserve);
    delete (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs;
    await rm(outputDir, { recursive: true, force: true });
  }
});

test('screenshot failures remain non-fatal to the business test', async () => {
  const outputDir = await mkdtemp(path.join(os.tmpdir(), 'evidence-helper-non-fatal-'));
  const previousOutputDir = process.env.PLAYWRIGHT_EVIDENCE_DIR;
  process.env.PLAYWRIGHT_EVIDENCE_DIR = outputDir;
  const calls: Array<{ fullPage?: boolean }> = [];

  try {
    await takeEvidenceScreenshot(
      {
        async screenshot(options: { fullPage?: boolean }) {
          calls.push({ fullPage: options.fullPage });
          throw new Error('simulated screenshot failure');
        },
      } as never,
      'non-fatal-failure',
    );

    expect(calls).toEqual([{ fullPage: true }, { fullPage: false }]);
  } finally {
    restoreEnv('PLAYWRIGHT_EVIDENCE_DIR', previousOutputDir);
    await rm(outputDir, { recursive: true, force: true });
  }
});

function restoreEnv(name: string, previousValue: string | undefined): void {
  if (previousValue === undefined) {
    delete process.env[name];
  } else {
    process.env[name] = previousValue;
  }
}

test('viewport fallback is capped to the remaining deadline budget', async () => {
  const outputDir = await mkdtemp(path.join(os.tmpdir(), 'evidence-helper-capped-'));
  const previousOutputDir = process.env.PLAYWRIGHT_EVIDENCE_DIR;
  process.env.PLAYWRIGHT_EVIDENCE_DIR = outputDir;
  (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs = Date.now() + 4000;
  const calls: Array<{ fullPage?: boolean; timeout?: number }> = [];

  try {
    await takeEvidenceScreenshot(
      {
        async screenshot(options: { fullPage?: boolean; timeout?: number }) {
          calls.push({ fullPage: options.fullPage, timeout: options.timeout });
          throw new Error('simulated bounded fallback failure');
        },
      } as never,
      'capped-fallback',
    );

    expect(calls).toHaveLength(1);
    expect(calls[0].fullPage).toBe(false);
    expect(calls[0].timeout).toBeGreaterThanOrEqual(500);
    expect(calls[0].timeout).toBeLessThanOrEqual(2500);
  } finally {
    restoreEnv('PLAYWRIGHT_EVIDENCE_DIR', previousOutputDir);
    delete (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs;
    await rm(outputDir, { recursive: true, force: true });
  }
});
