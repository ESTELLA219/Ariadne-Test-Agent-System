import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import type { Page, TestInfo } from '@playwright/test';

const MIN_SCREENSHOT_ATTEMPT_MS = 500;
export const ACTIVE_PAGE_CONTEXT_PREFIX = 'AGENT_ACTIVE_PAGE_CONTEXT:';

export type ActivePageFailureContext = {
  current_url: string;
  page_title: string;
  page_index: number;
  page_count: number;
  screenshot_path: string;
  page_snapshot_path: string;
  context_path: string;
  error_message: string;
};

export async function takeEvidenceScreenshot(page: Page, name: string): Promise<void> {
  const rawName = (name || 'evidence').trim() || 'evidence';
  const sanitizedName = rawName.replace(/[\\/]/g, '-');
  const extension = path.extname(sanitizedName).toLowerCase();
  const safeName = ['.png', '.jpg', '.jpeg'].includes(extension)
    ? sanitizedName
    : `${sanitizedName}.png`;
  const outputDir = process.env.PLAYWRIGHT_EVIDENCE_DIR || path.join(process.cwd(), 'test-results', 'evidence');
  const outputPath = path.join(outputDir, safeName);

  try {
    await mkdir(outputDir, { recursive: true });
  } catch (error) {
    console.warn(`Evidence screenshot skipped for ${safeName}: could not create output directory. ${formatError(error)}`);
    return;
  }

  const fullPage = evidenceFullPageEnabled();
  const fallbackRequestedMs = evidenceScreenshotFallbackTimeoutMs();
  const completionReserveMs = evidenceCompletionReserveMs();
  const primaryReserveMs = completionReserveMs + (fullPage ? fallbackRequestedMs : 0);
  const primaryTimeoutMs = screenshotTimeoutWithinBudget(evidenceScreenshotTimeoutMs(), primaryReserveMs);

  if (primaryTimeoutMs !== null) {
    try {
      await page.screenshot({
        path: outputPath,
        fullPage,
        timeout: primaryTimeoutMs,
      });
      return;
    } catch (error) {
      if (!fullPage) {
        console.warn(`Evidence screenshot skipped for ${safeName}: ${formatError(error)}`);
        return;
      }
      console.warn(`Evidence full-page screenshot failed for ${safeName}; retrying viewport screenshot. ${formatError(error)}`);
    }
  } else if (fullPage) {
    console.warn(`Evidence full-page screenshot skipped for ${safeName}: insufficient test time remains.`);
  } else {
    console.warn(`Evidence screenshot skipped for ${safeName}: insufficient test time remains.`);
    return;
  }

  const fallbackTimeoutMs = screenshotTimeoutWithinBudget(fallbackRequestedMs, completionReserveMs);
  if (fallbackTimeoutMs === null) {
    console.warn(`Evidence viewport screenshot skipped for ${safeName}: insufficient test time remains.`);
    return;
  }

  try {
    await page.screenshot({
      path: outputPath,
      fullPage: false,
      timeout: fallbackTimeoutMs,
    });
  } catch (error) {
    console.warn(`Evidence screenshot skipped for ${safeName}: ${formatError(error)}`);
  }
}

export async function captureActivePageFailureEvidence(
  activePage: Page,
  testInfo: TestInfo,
  error: unknown,
): Promise<ActivePageFailureContext> {
  const context = activePage.context();
  const openPages = context.pages().filter((candidate) => !candidate.isClosed());
  const evidencePage = !activePage.isClosed()
    ? activePage
    : openPages.at(-1) || activePage;
  const outputDir = testInfo.outputPath('active-page-evidence');
  const screenshotPath = path.join(outputDir, 'active-page-failure.png');
  const snapshotPath = path.join(outputDir, 'active-page-snapshot.txt');
  const contextPath = path.join(outputDir, 'active-page-context.json');
  await mkdir(outputDir, { recursive: true }).catch(() => undefined);

  const currentUrl = evidencePage.isClosed() ? '' : evidencePage.url();
  const pageTitle = evidencePage.isClosed()
    ? ''
    : await evidencePage.title().catch(() => '');
  let savedScreenshotPath = '';
  let savedSnapshotPath = '';

  if (!evidencePage.isClosed()) {
    const screenshotTimeout = screenshotTimeoutWithinBudget(5000, 250);
    if (screenshotTimeout !== null) {
      const saved = await evidencePage
        .screenshot({ path: screenshotPath, fullPage: false, timeout: screenshotTimeout })
        .then(() => true)
        .catch(() => false);
      if (saved) {
        savedScreenshotPath = screenshotPath;
      }
    }

    const snapshot = await activePageSnapshot(evidencePage);
    if (snapshot) {
      const saved = await writeFile(snapshotPath, snapshot, 'utf-8')
        .then(() => true)
        .catch(() => false);
      if (saved) {
        savedSnapshotPath = snapshotPath;
      }
    }
  }

  const failureContext: ActivePageFailureContext = {
    current_url: currentUrl,
    page_title: pageTitle,
    page_index: Math.max(0, openPages.indexOf(evidencePage)),
    page_count: openPages.length,
    screenshot_path: savedScreenshotPath,
    page_snapshot_path: savedSnapshotPath,
    context_path: contextPath,
    error_message: formatError(error).slice(0, 2000),
  };
  await writeFile(contextPath, JSON.stringify(failureContext, null, 2), 'utf-8').catch(() => undefined);
  console.error(`${ACTIVE_PAGE_CONTEXT_PREFIX}${JSON.stringify(failureContext)}`);
  return failureContext;
}

async function activePageSnapshot(page: Page): Promise<string> {
  const body = page.locator('body');
  const ariaSnapshot = await body.ariaSnapshot({ timeout: 1500 }).catch(() => '');
  if (ariaSnapshot.trim()) {
    return `# Active Page ARIA Snapshot\n\nURL: ${page.url()}\n\n${ariaSnapshot.trim()}\n`;
  }
  const visibleText = await body.innerText({ timeout: 1500 }).catch(() => '');
  if (!visibleText.trim()) {
    return '';
  }
  return `# Active Page Visible Text Snapshot\n\nURL: ${page.url()}\n\n${visibleText.trim().slice(0, 50000)}\n`;
}

function evidenceFullPageEnabled(): boolean {
  return !/^(0|false|no|off)$/i.test(process.env.PLAYWRIGHT_EVIDENCE_FULL_PAGE || '');
}

function evidenceScreenshotTimeoutMs(): number {
  return boundedNumber(process.env.PLAYWRIGHT_EVIDENCE_SCREENSHOT_TIMEOUT_MS, 8000, 1000, 60000);
}

function evidenceScreenshotFallbackTimeoutMs(): number {
  return boundedNumber(process.env.PLAYWRIGHT_EVIDENCE_SCREENSHOT_FALLBACK_TIMEOUT_MS, 3000, 500, 30000);
}

function evidenceCompletionReserveMs(): number {
  return boundedNumber(process.env.PLAYWRIGHT_EVIDENCE_COMPLETION_RESERVE_MS, 1500, 250, 15000);
}

function screenshotTimeoutWithinBudget(requestedMs: number, reserveAfterMs: number): number | null {
  const remainingMs = currentTestRemainingMs();
  if (remainingMs === null) {
    return requestedMs;
  }
  const allowedMs = Math.floor(remainingMs - reserveAfterMs);
  if (allowedMs < MIN_SCREENSHOT_ATTEMPT_MS) {
    return null;
  }
  return Math.max(MIN_SCREENSHOT_ATTEMPT_MS, Math.min(requestedMs, allowedMs));
}

function currentTestRemainingMs(): number | null {
  const deadlineMs = (globalThis as typeof globalThis & { __agentTestDeadlineMs?: number }).__agentTestDeadlineMs;
  if (!Number.isFinite(deadlineMs) || Number(deadlineMs) <= 0) {
    return null;
  }
  return Math.max(0, Number(deadlineMs) - Date.now());
}

function boundedNumber(rawValue: string | undefined, defaultValue: number, minimum: number, maximum: number): number {
  const value = Number(rawValue || defaultValue);
  if (!Number.isFinite(value)) {
    return defaultValue;
  }
  return Math.max(minimum, Math.min(maximum, value));
}

function formatError(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}
