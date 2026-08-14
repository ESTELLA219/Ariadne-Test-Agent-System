import type { Locator, Page } from '@playwright/test';

type DismissObstructiveOverlaysOptions = {
  timeout?: number;
  maxPasses?: number;
};

const OBSTRUCTIVE_TEXT = /小\s*助\s*手|智\s*能\s*助\s*手|客\s*服|在\s*线\s*客\s*服|帮\s*助|新\s*手\s*引\s*导|操\s*作\s*引\s*导|引\s*导|assistant|chat|support|customer service|guide|tour|tips/i;
const DISMISS_TEXT = /^(×|x|X|关\s*闭|收\s*起|最\s*小\s*化|我\s*知\s*道\s*了|知\s*道\s*了|不\s*再\s*提\s*示|跳\s*过|稍\s*后\s*再\s*说|Close|Dismiss|Got it|OK|Later|No thanks)$/i;

const OBSTRUCTIVE_CONTAINERS = [
  '[role="dialog"]',
  '[aria-modal="true"]',
  '.maxkb-mask',
  '.el-dialog',
  '.el-message-box',
  '.el-popover',
  '.el-notification',
  '.ant-modal',
  '.ant-popover',
  '.ant-notification',
  '.ant-drawer',
  '[class*="maxkb" i]',
  '[id*="maxkb" i]',
  '[class*="chatbot" i]',
  '[id*="chatbot" i]',
  '[class*="assistant" i]',
  '[class*="chat" i]',
  '[class*="helper" i]',
  '[class*="customer" i]',
  '[class*="service" i]',
  '[class*="guide" i]',
  '[class*="tour" i]',
  '[id*="assistant" i]',
  '[id*="chat" i]',
  '[id*="helper" i]',
  '[id*="customer" i]',
  '[id*="service" i]',
  '[id*="guide" i]',
  '[id*="tour" i]',
].join(', ');

const MAXKB_BLOCKERS = [
  '.maxkb-mask',
  '[class*="maxkb-mask" i]',
  '[class*="maxkb" i][class*="mask" i]',
  '[id*="maxkb" i][class*="mask" i]',
].join(', ');

const MAXKB_BLOCKER_STYLE = `
  .maxkb-mask,
  [class*="maxkb-mask" i],
  [class*="maxkb" i][class*="mask" i],
  [id*="maxkb" i][class*="mask" i] {
    display: none !important;
    pointer-events: none !important;
    visibility: hidden !important;
  }
`;

export async function dismissObstructiveOverlays(
  page: Page,
  options: DismissObstructiveOverlaysOptions = {},
): Promise<void> {
  const timeout = options.timeout ?? 1200;
  const maxPasses = options.maxPasses ?? 3;

  await neutralizeKnownBlockingMasks(page);

  for (let pass = 0; pass < maxPasses; pass += 1) {
    const clicked = await dismissOneOverlay(page, timeout);
    await neutralizeKnownBlockingMasks(page);
    if (!clicked) {
      return;
    }
    await page.waitForTimeout(250);
  }
}

async function dismissOneOverlay(page: Page, timeout: number): Promise<boolean> {
  const containers = page.locator(OBSTRUCTIVE_CONTAINERS).filter({ hasText: OBSTRUCTIVE_TEXT });
  const containerCount = await containers.count().catch(() => 0);

  for (let index = 0; index < containerCount; index += 1) {
    const container = containers.nth(index);
    if (!(await container.isVisible().catch(() => false))) {
      continue;
    }

    if (await clickFirstVisible(dismissCandidates(container), timeout)) {
      return true;
    }
  }

  return clickFirstVisible(globalDismissCandidates(page), timeout);
}

async function neutralizeKnownBlockingMasks(page: Page): Promise<void> {
  await page.addStyleTag({ content: MAXKB_BLOCKER_STYLE }).catch(() => undefined);

  const blockers = page.locator(MAXKB_BLOCKERS);
  const count = await blockers.count().catch(() => 0);
  for (let index = 0; index < count; index += 1) {
    await blockers
      .nth(index)
      .evaluate((element) => {
        const blocker = element as HTMLElement;
        blocker.style.setProperty('display', 'none', 'important');
        blocker.style.setProperty('pointer-events', 'none', 'important');
        blocker.style.setProperty('visibility', 'hidden', 'important');
      })
      .catch(() => undefined);
  }
}

function dismissCandidates(scope: Locator): Locator[] {
  return [
    scope.getByRole('button', { name: DISMISS_TEXT }),
    scope.getByLabel(DISMISS_TEXT),
    scope.getByTitle(DISMISS_TEXT),
    scope.getByText(DISMISS_TEXT),
    scope.locator('.maxkb-mask button, .maxkb-mask [role="button"], [class*="maxkb" i] [class*="close" i]'),
    scope.locator('[aria-label*="关闭"], [title*="关闭"], [class*="close" i], [class*="fold" i], [class*="minimize" i]'),
  ];
}

function globalDismissCandidates(page: Page): Locator[] {
  const assistantLike = page.locator(OBSTRUCTIVE_CONTAINERS).filter({ hasText: OBSTRUCTIVE_TEXT });
  return [
    assistantLike.getByRole('button', { name: DISMISS_TEXT }),
    assistantLike.getByLabel(DISMISS_TEXT),
    assistantLike.getByTitle(DISMISS_TEXT),
    assistantLike.getByText(DISMISS_TEXT),
    page.locator('.maxkb-mask button, .maxkb-mask [role="button"], [class*="maxkb" i] [class*="close" i]'),
    assistantLike.locator('[aria-label*="关闭"], [title*="关闭"], [class*="close" i], [class*="fold" i], [class*="minimize" i]'),
  ];
}

async function clickFirstVisible(candidates: Locator[], timeout: number): Promise<boolean> {
  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      const candidate = locator.nth(index);
      if (!(await candidate.isVisible().catch(() => false))) {
        continue;
      }
      const clicked = await candidate.click({ timeout }).then(() => true).catch(() => false);
      if (clicked) {
        return true;
      }
    }
  }
  return false;
}
