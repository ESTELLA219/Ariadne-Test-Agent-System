import { expect, type Locator, type Page } from '@playwright/test';
import { normalizeDisplayText } from './textMatching';

type TextMatcher = string | RegExp;

type ExpectPageOrPanelContainsOptions = {
  timeout?: number;
};

export async function expectPageOrPanelNotContains(
  page: Page,
  texts: TextMatcher | TextMatcher[],
  options: ExpectPageOrPanelContainsOptions = {},
): Promise<void> {
  const forbiddenTexts = (Array.isArray(texts) ? texts : [texts]).filter(Boolean);
  if (!forbiddenTexts.length) {
    throw new Error('expectPageOrPanelNotContains requires at least one text matcher.');
  }

  await expect
    .poll(
      async () => {
        const body = page.locator('body');
        const visibleText = normalizeText((await body.innerText({ timeout: 1000 }).catch(() => '')) || '');
        const accessibleNames = await visibleControlAccessibleNames(body);
        return forbiddenTexts.some(
          (matcher) =>
            textMatches(visibleText, matcher) || accessibleNames.some((name) => textMatches(name, matcher)),
        );
      },
      {
        message: `Expected page, dialog, drawer, and content panels not to contain: ${forbiddenTexts
          .map((item) => String(item))
          .join(', ')}`,
        timeout: options.timeout ?? 5000,
      },
    )
    .toBeFalsy();
}

const PAGE_OR_PANEL_SELECTOR = [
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
  '.ivu-modal',
  '.ivu-drawer',
  '.van-popup',
  '.modal',
  '.drawer',
  '[role="main"]',
  'main',
  '.app-main',
  '.el-main',
  '.page-container',
  '.page-content',
  '.main-content',
  '.content',
  'body',
].join(', ');

const ACCESSIBLE_CONTROL_SELECTOR = [
  'button',
  'a[href]',
  'input',
  'select',
  'textarea',
  '[role]',
  '[tabindex]:not([tabindex="-1"])',
  '[aria-label]',
  '[aria-labelledby]',
  '[title]',
].join(', ');

export async function expectPageOrPanelContains(
  page: Page,
  texts: TextMatcher | TextMatcher[],
  options: ExpectPageOrPanelContainsOptions = {},
): Promise<void> {
  const requiredTexts = (Array.isArray(texts) ? texts : [texts]).filter(Boolean);
  if (!requiredTexts.length) {
    throw new Error('expectPageOrPanelContains requires at least one text matcher.');
  }

  await expect
    .poll(
      async () => {
        return (await visibleContainerContainingAll(page, requiredTexts)) ? true : false;
      },
      {
        message: `Expected page, dialog, drawer, or content panel to contain: ${requiredTexts
          .map((item) => String(item))
          .join(', ')}`,
        timeout: options.timeout ?? 30000,
      },
    )
    .toBeTruthy();
}

async function visibleContainerContainingAll(page: Page, requiredTexts: TextMatcher[]): Promise<Locator | null> {
  const containers = page.locator(PAGE_OR_PANEL_SELECTOR);
  const count = Math.min(await containers.count().catch(() => 0), 80);

  for (let index = 0; index < count; index += 1) {
    const container = containers.nth(index);
    const visible = await container.isVisible({ timeout: 100 }).catch(() => false);
    if (!visible) {
      continue;
    }

    const text = normalizeText((await container.textContent({ timeout: 500 }).catch(() => '')) || '');
    if (requiredTexts.every((matcher) => textMatches(text, matcher))) {
      return container;
    }

    const accessibleNames = await visibleControlAccessibleNames(container);
    if (
      requiredTexts.every(
        (matcher) =>
          textMatches(text, matcher) || accessibleNames.some((name) => textMatches(name, matcher)),
      )
    ) {
      return container;
    }
  }

  return null;
}

async function visibleControlAccessibleNames(container: Locator): Promise<string[]> {
  return container
    .locator(ACCESSIBLE_CONTROL_SELECTOR)
    .evaluateAll((elements) => {
      const isVisible = (element: Element): boolean => {
        const style = window.getComputedStyle(element);
        if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
          return false;
        }
        const rect = (element as HTMLElement).getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      };

      const referencedText = (element: Element, attribute: string): string => {
        const ids = (element.getAttribute(attribute) || '').split(/\s+/).filter(Boolean);
        return ids
          .map((id) => document.getElementById(id)?.textContent || '')
          .join(' ')
          .trim();
      };

      const labelText = (element: Element): string => {
        const labelledBy = referencedText(element, 'aria-labelledby');
        if (labelledBy) {
          return labelledBy;
        }

        const ariaLabel = element.getAttribute('aria-label')?.trim();
        if (ariaLabel) {
          return ariaLabel;
        }

        const associatedLabels = (element as HTMLInputElement).labels;
        const nativeLabel = associatedLabels
          ? Array.from(associatedLabels)
              .map((label) => label.textContent || '')
              .join(' ')
              .trim()
          : '';
        if (nativeLabel) {
          return nativeLabel;
        }

        const valueText = element.getAttribute('aria-valuetext')?.trim();
        if (valueText) {
          return valueText;
        }

        const content = (element.textContent || '').trim();
        if (content) {
          return content;
        }

        const value = element.getAttribute('value')?.trim();
        if (value) {
          return value;
        }

        const placeholder = element.getAttribute('placeholder')?.trim();
        if (placeholder) {
          return placeholder;
        }

        const title = element.getAttribute('title')?.trim();
        if (title) {
          return title;
        }

        const alt = element.getAttribute('alt')?.trim();
        if (alt) {
          return alt;
        }

        return element.querySelector('svg title')?.textContent?.trim() || '';
      };

      return elements
        .filter(isVisible)
        .map(labelText)
        .filter((name) => Boolean(name));
    })
    .catch(() => []);
}

function textMatches(text: string, matcher: TextMatcher): boolean {
  if (matcher instanceof RegExp) {
    return matcher.test(text);
  }
  return normalizeDisplayText(text).includes(normalizeDisplayText(matcher));
}

function normalizeText(value: string): string {
  return value
    .replace(/\s+/g, ' ')
    .replace(/([\u3400-\u9fff])\s+(?=[\u3400-\u9fff])/g, '$1')
    .trim();
}
