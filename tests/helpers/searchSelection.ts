import type { Locator, Page } from '@playwright/test';
import { dismissObstructiveOverlays } from './overlay';
import { searchByLabel } from './searchLocator';
import { displayTextExactPattern } from './textMatching';

type SearchAndSelectOptions = {
  label: string;
  value: string;
  resultText: string;
  timeout?: number;
};

type RankedResult = {
  index: number;
  score: number;
  summary: string;
};

export async function searchAndSelectResult(page: Page, options: SearchAndSelectOptions): Promise<Page> {
  const timeout = options.timeout ?? 30000;
  const deadline = Date.now() + timeout;
  await searchByLabel(page, { label: options.label, value: options.value, timeout });
  await dismissObstructiveOverlays(page);

  const exactResults = page.getByText(displayTextExactPattern(options.resultText));
  const ranked = await waitForRankedResults(exactResults, deadline);
  if (!ranked.length) {
    throw new Error(
      `\u641c\u7d22\u201c${options.value}\u201d\u540e\u672a\u627e\u5230\u53ef\u70b9\u51fb\u7684\u76ee\u6807\u7ed3\u679c\u201c${options.resultText}\u201d\u3002`,
    );
  }

  const baselineUrl = page.url();
  const baseline = await pageStateSignature(page);
  const attempted: string[] = [];
  for (const rankedResult of ranked.slice(0, 5)) {
    if (Date.now() >= deadline) {
      break;
    }
    const textNode = exactResults.nth(rankedResult.index);
    const target = await nearestClickable(textNode);
    if (!(await target.isVisible().catch(() => false))) {
      continue;
    }
    attempted.push(rankedResult.summary);

    const pagesBeforeClick = new Set(page.context().pages());
    try {
      await target.scrollIntoViewIfNeeded().catch(() => undefined);
      await target.click({ timeout: Math.min(8000, Math.max(1000, deadline - Date.now())) });
    } catch {
      await dismissObstructiveOverlays(page);
      await target.click({ timeout: Math.min(8000, Math.max(1000, deadline - Date.now())) });
    }

    // A platform-hosted run can open the target page several seconds after
    // the click.  Poll the context rather than racing one short popup event
    // against a weak DOM signature: the original workbench can change its
    // loading text while the real target tab is still being created.  The
    // outcome helper keeps polling for a late page after a same-page change
    // and only accepts the original page when the result has truly gone away
    // or the URL changed.
    const outcome = await waitForNavigationOutcome(
      page,
      pagesBeforeClick,
      baseline,
      baselineUrl,
      options.resultText,
      deadline,
    );
    const activePage = outcome.openedPage || page;
    if (activePage !== page) {
      await activePage.waitForLoadState('domcontentloaded', { timeout: 10000 }).catch(() => undefined);
      await activePage.bringToFront().catch(() => undefined);
      return activePage;
    }

    if (outcome.stateChanged) {
      await dismissObstructiveOverlays(page);
      return page;
    }
  }

  throw new Error(
    `\u641c\u7d22\u201c${options.value}\u201d\u540e\u5df2\u770b\u5230\u7ed3\u679c\u201c${options.resultText}\u201d\uff0c` +
      `\u4f46\u5c1d\u8bd5\u4e86 ${attempted.length} \u4e2a\u53ef\u89c1\u5019\u9009\u540e\u9875\u9762\u4ecd\u65e0\u53ef\u9a8c\u8bc1\u53d8\u5316\u3002` +
      '\u8fd9\u8868\u660e\u5f53\u524d\u5019\u9009\u4e0d\u662f\u771f\u5b9e\u5165\u53e3\uff0c\u6216\u70b9\u51fb\u88ab\u906e\u6321\uff1b\u4e0d\u5e94\u7ee7\u7eed\u6267\u884c\u540e\u7eed\u65ad\u8a00\u3002',
  );
}

async function waitForRankedResults(locator: Locator, deadline: number): Promise<RankedResult[]> {
  while (Date.now() < deadline) {
    const ranked = await rankVisibleResults(locator);
    if (ranked.length) {
      return ranked;
    }
    await delay(150);
  }
  return [];
}

async function rankVisibleResults(locator: Locator): Promise<RankedResult[]> {
  const results = await locator.evaluateAll((elements): RankedResult[] => {
    const visible = (element: Element): boolean => {
      if (!(element instanceof HTMLElement)) return false;
      const style = window.getComputedStyle(element);
      const rect = element.getBoundingClientRect();
      return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
    };
    return elements.map((element, index) => {
      if (!(element instanceof HTMLElement) || !visible(element)) {
        return { index, score: -1, summary: `#${index}:hidden` };
      }
      const style = window.getComputedStyle(element);
      const tag = element.tagName.toLowerCase();
      const role = (element.getAttribute('role') || '').toLowerCase();
      const clickableAncestor = element.closest('a,button,[role="link"],[role="button"],[role="menuitem"],[role="tab"],[onclick],[tabindex]');
      let score = 10;
      const reasons: string[] = [];
      if (style.cursor === 'pointer') { score += 120; reasons.push('cursor=pointer'); }
      if (['a', 'button'].includes(tag)) { score += 110; reasons.push(tag); }
      if (['link', 'button', 'menuitem', 'tab'].includes(role)) { score += 100; reasons.push(`role=${role}`); }
      if (clickableAncestor && clickableAncestor !== element) { score += 80; reasons.push('clickable ancestor'); }
      if (element.children.length === 0) { score += 20; reasons.push('leaf text'); }
      return { index, score, summary: `#${index}:${reasons.join(',') || 'visible text'}` };
    });
  }).catch(() => [] as RankedResult[]);
  return results.filter((item) => item.score >= 0).sort((a, b) => b.score - a.score);
}

async function nearestClickable(locator: Locator): Promise<Locator> {
  const ancestor = locator.locator(
    'xpath=ancestor-or-self::*[self::a or self::button or @role="link" or @role="button" or @role="menuitem" or @role="tab" or @onclick or @tabindex][1]',
  );
  if ((await ancestor.count().catch(() => 0)) > 0 && (await ancestor.first().isVisible().catch(() => false))) {
    return ancestor.first();
  }
  return locator;
}

type NavigationOutcome = {
  openedPage: Page | null;
  stateChanged: boolean;
};

async function waitForNavigationOutcome(
  page: Page,
  pagesBeforeClick: Set<Page>,
  baseline: string,
  baselineUrl: string,
  resultText: string,
  deadline: number,
): Promise<NavigationOutcome> {
  // Keep the per-candidate wait bounded, but long enough for the platform's
  // headed runner to create a popup after its workbench loading transition.
  const navigationDeadline = Math.min(deadline, Date.now() + 10000);
  while (Date.now() < navigationDeadline) {
    const openedPage = newestPageSince(page, pagesBeforeClick);
    if (openedPage) {
      return { openedPage, stateChanged: false };
    }

    const signatureChanged = (await pageStateSignature(page)) !== baseline;
    if (signatureChanged) {
      const resultStillVisible = await hasVisibleExactResult(page, resultText);
      const strongSamePageChange = page.url() !== baselineUrl || !resultStillVisible;
      if (strongSamePageChange) {
        // A same-page navigation is valid, but still give an already-started
        // popup a short final chance before committing to the old Page.
        const graceDeadline = Math.min(navigationDeadline, Date.now() + 1000);
        while (Date.now() < graceDeadline) {
          const latePage = newestPageSince(page, pagesBeforeClick);
          if (latePage) {
            return { openedPage: latePage, stateChanged: false };
          }
          await delay(100);
        }
        return { openedPage: null, stateChanged: true };
      }
      // The result is still visible and only a loading/overlay signature
      // changed.  Keep polling for the real popup instead of treating this as
      // a completed navigation.
    }

    await delay(150);
  }

  const openedPage = newestPageSince(page, pagesBeforeClick);
  return {
    openedPage,
    // A transient loading signature alone is not a verified navigation.  If
    // no new page appeared and the exact result stayed visible, let the
    // caller try another candidate (and eventually fail closed) instead of
    // sending the stale workbench into downstream actions.
    stateChanged: false,
  };
}

function newestPageSince(page: Page, pagesBeforeClick: Set<Page>): Page | null {
  const pages = page
    .context()
    .pages()
    .filter((candidate) => !candidate.isClosed() && !pagesBeforeClick.has(candidate));
  return pages.at(-1) || null;
}

async function hasVisibleExactResult(page: Page, resultText: string): Promise<boolean> {
  const results = page.getByText(displayTextExactPattern(resultText));
  const count = Math.min(await results.count().catch(() => 0), 20);
  for (let index = 0; index < count; index += 1) {
    if (await results.nth(index).isVisible().catch(() => false)) {
      return true;
    }
  }
  return false;
}

async function pageStateSignature(page: Page): Promise<string> {
  return page.evaluate(() => {
    const root =
      document.querySelector('[role="main"], main, .app-main, .page-container, .page-content') || document.body;
    const text = (root instanceof HTMLElement ? root.innerText : document.body?.innerText || '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 12000);
    const surfaces = Array.from(
      document.querySelectorAll('[role="dialog"], [aria-modal="true"], .el-dialog, .ant-modal, .el-drawer, .ant-drawer'),
    ).filter((element) => {
      if (!(element instanceof HTMLElement)) return false;
      const style = window.getComputedStyle(element);
      return style.display !== 'none' && style.visibility !== 'hidden';
    }).length;
    return `${location.href}|${document.title}|${surfaces}|${text}`;
  }).catch(() => page.url());
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
