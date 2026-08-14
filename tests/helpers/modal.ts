import { expect, type Locator, type Page } from '@playwright/test';
import { escapeRegExp } from './locator';

type ModalTitle = string | RegExp;

type ExpectModalOpenOptions = {
  title?: ModalTitle;
  timeout?: number;
};

type CloseModalOptions = {
  title?: ModalTitle;
  timeout?: number;
};

const MODAL_CONTAINER_SELECTOR = [
  '[role="dialog"]',
  '[role="alertdialog"]',
  '[aria-modal="true"]',

  // Element UI / Element Plus
  '.el-dialog',
  '.el-dialog__wrapper',
  '.el-overlay-dialog',
  '.el-message-box',
  '.el-drawer',

  // Ant Design
  '.ant-modal',
  '.ant-modal-root',
  '.ant-modal-wrap',
  '.ant-drawer',

  // Arco Design
  '.arco-modal',
  '.arco-modal-wrapper',
  '.arco-drawer',

  // Naive UI
  '.n-modal',
  '.n-dialog',
  '.n-drawer',

  // TDesign
  '.t-dialog',
  '.t-dialog__ctx',
  '.t-drawer',

  // iView / View UI
  '.ivu-modal',
  '.ivu-drawer',

  // Semi Design
  '.semi-modal',
  '.semi-modal-wrap',
  '.semi-drawer',

  // Vant / mobile
  '.van-dialog',
  '.van-popup',

  // VXE / Avue / Layui / Bootstrap / generic
  '.vxe-modal--wrapper',
  '.vxe-modal--box',
  '.avue-dialog',
  '.layui-layer',
  '.modal',
  '.modal-dialog',
  '.offcanvas',
  '.drawer',

  // Last-resort generic containers. Keep these at the end.
  '[class*="dialog" i]',
  '[class*="modal" i]',
  '[class*="drawer" i]',
  '[class*="popup" i]',
].join(', ');

const CLOSE_BUTTON_TEXT =
  /^(close|dismiss|cancel|back|return|x|×|✕|✖|关\s*闭|取\s*消|返\s*回|收\s*起|知\s*道\s*了|我\s*知\s*道\s*了)$/i;

const CLOSE_ICON_SELECTOR = [
  // Element UI / Element Plus
  '.el-dialog__headerbtn',
  '.el-dialog__close',
  '.el-message-box__headerbtn',
  '.el-drawer__close-btn',
  '.el-icon-close',
  '.el-icon-circle-close',

  // Ant Design
  '.ant-modal-close',
  '.ant-modal-close-x',
  '.ant-drawer-close',

  // Arco Design
  '.arco-modal-close-icon',
  '.arco-modal-close-btn',
  '.arco-drawer-close-icon',
  '.arco-icon-close',

  // Naive UI
  '.n-base-close',
  '.n-dialog__close',
  '.n-drawer-header__close',

  // TDesign
  '.t-dialog__close',
  '.t-drawer__close',
  '.t-icon-close',

  // iView / View UI
  '.ivu-modal-close',
  '.ivu-drawer-close',

  // Semi Design
  '.semi-modal-close',
  '.semi-drawer-close',

  // Vant / mobile
  '.van-dialog__close',
  '.van-popup__close-icon',
  '.van-icon-cross',

  // VXE / Avue / Layui / Bootstrap / generic
  '.vxe-modal--close-btn',
  '.avue-dialog__close',
  '.layui-layer-close',
  '.btn-close',
  '.modal-close',
  '.drawer-close',
  '.close',
  '.close-button',
  '.close-btn',
  '.icon-close',

  '[data-dismiss="modal"]',
  '[data-bs-dismiss="modal"]',
  '[data-testid*="close" i]',
  '[data-test*="close" i]',
  '[data-cy*="close" i]',
  '[aria-label*="close" i]',
  '[aria-label*="关闭"]',
  '[title*="close" i]',
  '[title*="关闭"]',
  '[class*="close" i]',
  '[class*="icon-close" i]',
].join(', ');

export async function expectModalOpen(page: Page, options: ExpectModalOpenOptions = {}): Promise<void> {
  const { title, timeout = 10000 } = options;

  await expect
    .poll(async () => visibleModalCount(page, title), {
      message: title ? `Expected modal or drawer containing "${String(title)}" to be visible` : 'Expected a modal or drawer to be visible',
      timeout,
    })
    .toBeGreaterThan(0);
}

export async function closeModal(page: Page, options: CloseModalOptions = {}): Promise<void> {
  const { title, timeout = 10000 } = options;
  const deadline = Date.now() + timeout;
  let lastError = '';

  while (Date.now() <= deadline) {
    const beforeCount = await visibleModalCount(page, title);
    if (beforeCount === 0) {
      return;
    }

    const modal = await firstVisibleModal(page, title, Math.min(2500, Math.max(500, deadline - Date.now()))).catch((error) => {
      lastError = error instanceof Error ? error.message : String(error);
      return null;
    });

    if (!modal) {
      await page.waitForTimeout(200);
      continue;
    }

    const remainingTimeout = Math.max(500, deadline - Date.now());

    if (await tryClickCloseControl(page, modal, remainingTimeout)) {
      if (await waitForModalClosed(page, title, Math.min(remainingTimeout, 5000))) {
        return;
      }
    }

    await page.keyboard.press('Escape').catch((error) => {
      lastError = error instanceof Error ? error.message : String(error);
    });
    if (await waitForModalClosed(page, title, Math.min(remainingTimeout, 3000))) {
      return;
    }

    if (await tryClickBackdrop(page, modal)) {
      if (await waitForModalClosed(page, title, Math.min(remainingTimeout, 3000))) {
        return;
      }
    }

    await page.waitForTimeout(250);
  }

  throw new Error(
    title
      ? `Expected modal or drawer containing "${String(title)}" to be closed. Last close attempt error: ${lastError || 'none'}`
      : `Expected modal or drawer to be closed. Last close attempt error: ${lastError || 'none'}`,
  );
}

export async function expectModalClosed(page: Page, options: CloseModalOptions = {}): Promise<void> {
  const { title, timeout = 10000 } = options;

  await expect
    .poll(async () => visibleModalCount(page, title), {
      message: title ? `Expected modal or drawer containing "${String(title)}" to be closed` : 'Expected all modals or drawers to be closed',
      timeout,
    })
    .toBe(0);
}

function modalCandidates(page: Page, title?: ModalTitle): Locator {
  const base = page.locator(MODAL_CONTAINER_SELECTOR);
  if (!title) {
    return base;
  }

  return base.filter({ hasText: flexibleTextPattern(title) });
}

function flexibleTextPattern(text: ModalTitle): RegExp {
  if (text instanceof RegExp) {
    return text;
  }

  const compact = Array.from(text).filter((character) => character.trim()).join('');
  if (!compact) {
    return new RegExp(escapeRegExp(text));
  }

  return new RegExp(Array.from(compact).map((character) => escapeRegExp(character)).join('\\s*'), 'i');
}

async function firstVisibleModal(page: Page, title: ModalTitle | undefined, timeout: number): Promise<Locator> {
  const deadline = Date.now() + timeout;

  while (Date.now() <= deadline) {
    const locator = modalCandidates(page, title);
    const count = await locator.count().catch(() => 0);

    // Prefer the last visible candidate because nested/stacked modals are usually rendered later.
    for (let index = count - 1; index >= 0; index -= 1) {
      const candidate = locator.nth(index);
      if (await isEffectivelyVisible(candidate)) {
        return candidate;
      }
    }

    await page.waitForTimeout(200);
  }

  throw new Error(title ? `Could not find visible modal or drawer containing "${String(title)}".` : 'Could not find visible modal or drawer.');
}

async function visibleModalCount(page: Page, title?: ModalTitle): Promise<number> {
  const titlePattern = title ? flexibleTextPattern(title) : undefined;
  const locator = title ? page.locator(MODAL_CONTAINER_SELECTOR).filter({ hasText: titlePattern }) : page.locator(MODAL_CONTAINER_SELECTOR);
  const count = await locator.count().catch(() => 0);

  let total = 0;
  for (let index = 0; index < count; index += 1) {
    const candidate = locator.nth(index);
    if (await isEffectivelyVisible(candidate)) {
      total += 1;
    }
  }
  return total;
}

function closeCandidates(scope: Locator): Locator[] {
  return [
    // Prefer semantically correct buttons first.
    scope.getByRole('button', { name: CLOSE_BUTTON_TEXT }),
    scope.getByRole('link', { name: CLOSE_BUTTON_TEXT }),
    scope.getByLabel(CLOSE_BUTTON_TEXT),
    scope.getByTitle(CLOSE_BUTTON_TEXT),

    // Some UI libraries render a text span/div instead of a real button.
    scope.locator('button, [role="button"], a').filter({ hasText: CLOSE_BUTTON_TEXT }),
    scope.getByText(CLOSE_BUTTON_TEXT),

    // Icon-only close controls.
    scope.locator(CLOSE_ICON_SELECTOR),
  ];
}

async function tryClickCloseControl(page: Page, modal: Locator, timeout: number): Promise<boolean> {
  const candidates = closeCandidates(modal);

  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    for (let index = count - 1; index >= 0; index -= 1) {
      const candidate = locator.nth(index);
      if (!(await isEffectivelyVisible(candidate))) {
        continue;
      }

      await candidate.scrollIntoViewIfNeeded().catch(() => undefined);

      if (await candidate.click({ timeout: Math.min(timeout, 2000) }).then(() => true).catch(() => false)) {
        return true;
      }

      if (await candidate.click({ timeout: Math.min(timeout, 2000), force: true }).then(() => true).catch(() => false)) {
        return true;
      }

      if (
        await candidate
          .evaluate((element) => {
            (element as HTMLElement).click();
          })
          .then(() => true)
          .catch(() => false)
      ) {
        return true;
      }
    }
  }

  // Sometimes the close icon is outside the modal content but inside the framework wrapper.
  const globalClose = page.locator(CLOSE_ICON_SELECTOR);
  const globalCount = await globalClose.count().catch(() => 0);
  for (let index = globalCount - 1; index >= 0; index -= 1) {
    const candidate = globalClose.nth(index);
    if (!(await isEffectivelyVisible(candidate))) {
      continue;
    }
    if (await candidate.click({ timeout: Math.min(timeout, 1500) }).then(() => true).catch(() => false)) {
      return true;
    }
    if (await candidate.click({ timeout: Math.min(timeout, 1500), force: true }).then(() => true).catch(() => false)) {
      return true;
    }
  }

  return false;
}

async function waitForModalClosed(page: Page, title: ModalTitle | undefined, timeout: number): Promise<boolean> {
  const deadline = Date.now() + timeout;

  while (Date.now() <= deadline) {
    if ((await visibleModalCount(page, title)) === 0) {
      await page.waitForLoadState('networkidle', { timeout: 1000 }).catch(() => undefined);
      return true;
    }
    await page.waitForTimeout(200);
  }

  return false;
}

async function tryClickBackdrop(page: Page, modal: Locator): Promise<boolean> {
  const box = await modal.boundingBox().catch(() => null);
  const viewport = page.viewportSize();
  if (!box || !viewport) {
    return false;
  }

  const points = [
    { x: 8, y: 8 },
    { x: viewport.width - 8, y: 8 },
    { x: 8, y: viewport.height - 8 },
    { x: viewport.width - 8, y: viewport.height - 8 },
  ].filter((point) => point.x < box.x || point.x > box.x + box.width || point.y < box.y || point.y > box.y + box.height);

  for (const point of points) {
    const clicked = await page.mouse.click(point.x, point.y).then(() => true).catch(() => false);
    if (clicked) {
      return true;
    }
  }

  return false;
}

async function isEffectivelyVisible(locator: Locator): Promise<boolean> {
  if (!(await locator.isVisible().catch(() => false))) {
    return false;
  }

  return locator
    .evaluate((element) => {
      const target = element as HTMLElement;
      const style = window.getComputedStyle(target);
      const box = target.getBoundingClientRect();

      if (target.closest('[aria-hidden="true"], [hidden], [inert]')) {
        return false;
      }

      if (style.display === 'none' || style.visibility === 'hidden') {
        return false;
      }

      if (Number(style.opacity) === 0) {
        return false;
      }

      return box.width > 0 && box.height > 0;
    })
    .catch(() => false);
}
