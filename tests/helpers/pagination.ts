import { expect, type Locator, type Page } from '@playwright/test';

type ClickPaginationPageOptions = {
  timeout?: number;
};

const PAGINATION_ROOTS = [
  '.el-pagination',
  '.ant-pagination',
  '.arco-pagination',
  '.n-pagination',
  '.t-pagination',
  '[class*="pagination" i]',
  'nav[aria-label*="pagination" i]',
  '[role="navigation"][aria-label*="page" i]',
];
const PAGINATION_SELECTOR = PAGINATION_ROOTS.join(', ');
const CURRENT_PAGE_SELECTOR = PAGINATION_ROOTS.flatMap((root) => [
  `${root} [aria-current="page"]`,
  `${root} .active`,
  `${root} .is-active`,
]).join(', ');

export async function clickPaginationPage(
  page: Page,
  pageNumber: number,
  options: ClickPaginationPageOptions = {},
): Promise<void> {
  if (!Number.isInteger(pageNumber) || pageNumber < 1) {
    throw new Error('clickPaginationPage requires a positive integer page number.');
  }
  const timeout = options.timeout ?? 30000;
  const roots = page.locator(PAGINATION_SELECTOR);
  const rootCount = await roots.count().catch(() => 0);
  const candidates: Locator[] = [];
  const accessibleName = new RegExp(`^(?:第\\s*)?${pageNumber}(?:\\s*页|\\s*page)?$`, 'i');
  const visibleNumber = new RegExp(`^\\s*${pageNumber}\\s*$`);

  for (let index = 0; index < Math.min(rootCount, 20); index += 1) {
    const root = roots.nth(index);
    candidates.push(
      root.getByRole('listitem', { name: accessibleName }),
      root.getByRole('button', { name: accessibleName }),
      root.getByRole('link', { name: accessibleName }),
      root.locator('li, button, a, [role="button"], [role="link"]').filter({ hasText: visibleNumber }),
    );
  }
  if (!candidates.length) {
    candidates.push(
      page.getByRole('listitem', { name: accessibleName }),
      page.getByRole('button', { name: accessibleName }),
      page.getByRole('link', { name: accessibleName }),
    );
  }

  const target = await uniqueVisibleCandidate(candidates, timeout, pageNumber);
  await target.click({ timeout });

  await expect
    .poll(
      async () => {
        const current = await target.getAttribute('aria-current').catch(() => null);
        const className = (await target.getAttribute('class').catch(() => '')) || '';
        if (current === 'page' || /(?:^|\s)(?:active|current|is-active)(?:\s|$)/i.test(className)) {
          return true;
        }
        const currentPage = page.locator(CURRENT_PAGE_SELECTOR);
        const currentText = (await currentPage.first().innerText({ timeout: 200 }).catch(() => '')).trim();
        if (currentText === String(pageNumber)) return true;
        const inputs = page.locator(`${PAGINATION_SELECTOR} input`);
        const count = Math.min(await inputs.count().catch(() => 0), 10);
        for (let index = 0; index < count; index += 1) {
          if ((await inputs.nth(index).inputValue().catch(() => '')) === String(pageNumber)) return true;
        }
        return false;
      },
      { message: `Expected pagination page ${pageNumber} to become current.`, timeout },
    )
    .toBeTruthy();
}

async function uniqueVisibleCandidate(
  candidates: Locator[],
  timeout: number,
  pageNumber: number,
): Promise<Locator> {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const visible: Locator[] = [];
    const seen = new Set<string>();
    for (const candidate of candidates) {
      const count = Math.min(await candidate.count().catch(() => 0), 20);
      for (let index = 0; index < count; index += 1) {
        const item = candidate.nth(index);
        if (!(await item.isVisible({ timeout: 100 }).catch(() => false))) continue;
        const key = await item.evaluate((node) => {
          const element = node as HTMLElement;
          return `${element.tagName}|${element.getAttribute('aria-label') || ''}|${element.innerText || ''}|${element.outerHTML.slice(0, 240)}`;
        });
        if (!seen.has(key)) {
          seen.add(key);
          visible.push(item);
        }
      }
    }
    if (visible.length === 1) return visible[0];
    if (visible.length > 1) {
      throw new Error(`Pagination page ${pageNumber} is ambiguous: ${visible.length} visible candidates.`);
    }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`Pagination page ${pageNumber} was not visible within ${timeout}ms.`);
}
