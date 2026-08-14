import { expect, type Locator, type Page } from '@playwright/test';
import { closeModal, expectModalClosed } from './modal';
import { displayTextContainsPattern, normalizeDisplayText } from './textMatching';

type ReturnFromDetailOptions = {
  title?: string | RegExp;
  timeout?: number;
};

const MODAL_OR_DRAWER_SELECTOR = [
  '[role="dialog"]',
  '[role="alertdialog"]',
  '[aria-modal="true"]',
  '.el-dialog',
  '.el-drawer',
  '.ant-modal',
  '.ant-drawer',
  '.arco-modal',
  '.arco-drawer',
  '.n-modal',
  '.n-drawer',
  '.t-dialog',
  '.t-drawer',
].join(', ');

const RETURN_CONTROL_NAME = /^(?:\u8fd4\s*\u56de|\u8fd4\s*\u56de\s*\u5217\s*\u8868|\u8fd4\s*\u56de\s*\u4e0a\s*\u4e00\s*\u9875|\u5173\s*\u95ed|back|return|close)$/i;

export async function returnFromDetail(
  page: Page,
  options: ReturnFromDetailOptions = {},
): Promise<Page> {
  const timeout = options.timeout ?? 30000;
  // The business application itself may have been opened from a workbench
  // tab. In that case page.opener() identifies the application entry, not the
  // detail shape. Always close an in-page detail surface before considering
  // whether the entire current page is a detail popup.
  if (await hasVisibleModalOrDrawer(page, options.title)) {
    await closeModal(page, { title: options.title, timeout });
    await expectModalClosed(page, { title: options.title, timeout });
    return page;
  }

  const beforeUrl = page.url();
  const beforeDetailSignature = await detailSignature(page);
  const returnControl = await firstVisibleReturnControl(page);
  if (returnControl) {
    await returnControl.click({ timeout: Math.min(timeout, 10000) });
  } else {
    const opener = await page.opener();
    const standaloneDetailProven = Boolean(
      opener && !opener.isClosed() && (await isStandaloneDetailPage(page, options.title)),
    );
    const response = await page.goBack({ waitUntil: 'domcontentloaded', timeout }).catch(() => null);
    const afterHistoryUrl = page.url();
    const historyChanged =
      Boolean(response) ||
      afterHistoryUrl !== beforeUrl ||
      (await detailSignature(page)) !== beforeDetailSignature;

    if (historyChanged && !isBlankPageUrl(afterHistoryUrl)) {
      // A long-lived application tab can itself have an opener. Prefer its own
      // history transition so returning from an in-app detail never closes the
      // whole business application.
    } else if (opener && !opener.isClosed() && standaloneDetailProven) {
      await page.close();
      await opener.bringToFront().catch(() => undefined);
      await expect(opener.locator('body')).toBeVisible({ timeout });
      return opener;
    } else {
      if (historyChanged && isBlankPageUrl(afterHistoryUrl)) {
        await page.goForward({ waitUntil: 'domcontentloaded', timeout: Math.min(timeout, 5000) }).catch(() => null);
      }
      throw new Error(
        opener && !opener.isClosed()
          ? 'Could not prove that the opener-backed page itself is a standalone detail popup; refusing to close the business application page.'
          : 'Could not return from the detail view: no close/back control or browser history transition was available.',
      );
    }
  }

  await expect
    .poll(
      async () => page.url() !== beforeUrl || (await detailSignature(page)) !== beforeDetailSignature,
      {
        message: 'Expected closing or returning from the detail view to change the page state',
        timeout,
      },
    )
    .toBeTruthy();
  await expect(page.locator('body')).toBeVisible({ timeout });
  return page;
}

async function hasVisibleModalOrDrawer(page: Page, title?: string | RegExp): Promise<boolean> {
  const base = page.locator(MODAL_OR_DRAWER_SELECTOR);
  const titlePattern = typeof title === 'string' ? displayTextContainsPattern(title) : title;
  const candidates = titlePattern ? base.filter({ hasText: titlePattern }) : base;
  const count = await candidates.count().catch(() => 0);
  for (let index = count - 1; index >= 0; index -= 1) {
    if (await candidates.nth(index).isVisible().catch(() => false)) {
      return true;
    }
  }
  return false;
}

async function isStandaloneDetailPage(page: Page, title?: string | RegExp): Promise<boolean> {
  const url = page.url();
  const routeSignalsDetail = /(?:^|[/#?&=_-])(?:detail|details|view|preview|record-info|详情|查看)(?:$|[/#?&=_-])/iu.test(
    decodeURIComponent(url),
  );
  if (routeSignalsDetail) {
    return true;
  }

  const pageTitle = await page.title().catch(() => '');
  const mainHeading = await page
    .locator('h1, h2, [role="heading"]')
    .first()
    .innerText({ timeout: 300 })
    .catch(() => '');
  if (typeof title === 'string' && normalizeDisplayText(title)) {
    const expected = normalizeDisplayText(title).toLocaleLowerCase();
    return [pageTitle, mainHeading].some((value) =>
      normalizeDisplayText(value).toLocaleLowerCase().includes(expected),
    );
  }
  if (title instanceof RegExp) {
    return [pageTitle, mainHeading].some((value) => {
      title.lastIndex = 0;
      return title.test(value);
    });
  }
  return /(?:detail|details|view|preview|详情|查看)/iu.test(`${pageTitle}\n${mainHeading}`);
}

function isBlankPageUrl(url: string): boolean {
  return !url || /^(?:about:blank|data:text\/html(?:,|$))/iu.test(url);
}

async function firstVisibleReturnControl(page: Page): Promise<Locator | null> {
  const candidates = [
    page.getByRole('button', { name: RETURN_CONTROL_NAME }),
    page.getByRole('link', { name: RETURN_CONTROL_NAME }),
    page.getByText(RETURN_CONTROL_NAME, { exact: true }),
  ];
  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      const candidate = locator.nth(index);
      if (await candidate.isVisible().catch(() => false)) {
        return candidate;
      }
    }
  }
  return null;
}

async function detailSignature(page: Page): Promise<string> {
  const url = page.url();
  const breadcrumb = await page
    .locator('[aria-label*="breadcrumb" i], nav, .breadcrumb, .el-breadcrumb')
    .first()
    .innerText({ timeout: 200 })
    .catch(() => '');
  const selectedTab = await page
    .locator('[role="tab"][aria-selected="true"], [role="tabpanel"]:visible')
    .first()
    .innerText({ timeout: 200 })
    .catch(() => '');
  const bodyPrefix = await page
    .locator('body')
    .innerText()
    .then((text) => text.replace(/\s+/g, ' ').slice(0, 500))
    .catch(() => '');
  return `${url}\n${breadcrumb}\n${selectedTab}\n${bodyPrefix}`;
}
