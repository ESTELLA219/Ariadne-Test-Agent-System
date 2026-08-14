import type { Locator, Page } from '@playwright/test';
import { firstVisible } from './locator';
import { dismissObstructiveOverlays } from './overlay';
import { displayTextContainsPattern } from './textMatching';

type SearchByLabelOptions = {
  label: string;
  value: string;
  timeout?: number;
};

export async function searchByLabel(page: Page, options: SearchByLabelOptions): Promise<void> {
  const timeout = options.timeout ?? 30000;
  const labelPattern = displayTextContainsPattern(options.label);
  await dismissObstructiveOverlays(page);

  const field = await firstVisible(
    [
      page.getByRole('searchbox', { name: labelPattern }),
      page.getByRole('textbox', { name: labelPattern }),
      page.getByLabel(labelPattern),
      page.getByPlaceholder(labelPattern),
      page.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="search" i]'),
    ],
    `search field "${options.label}"`,
    { timeout },
  );
  await field.fill(options.value, { timeout });

  // Enterprise portals commonly filter entries as the user types. Avoid clicking an
  // unrelated global "Search" label when the requested result is already visible.
  if (await textBecomesVisible(page, options.value, Math.min(timeout, 1500))) {
    return;
  }

  const submit = await findVisibleSubmitControl(page, field, timeout);
  if (submit) {
    await submit.click({ timeout: Math.min(timeout, 10000) });
    return;
  }
  await field.press('Enter', { timeout: Math.min(timeout, 10000) });
}

async function findVisibleSubmitControl(page: Page, field: Locator, timeout: number): Promise<Locator | null> {
  const searchButton = /search|查\s*询|搜\s*索/i;
  const candidates = [
    field.locator('xpath=ancestor::form[1]').getByRole('button', { name: searchButton }),
    field.locator('xpath=ancestor::*[contains(@class, "input") or contains(@class, "search")][1]').getByRole('button'),
    page.getByRole('button', { name: searchButton }),
    page.locator('button[type="submit"], input[type="submit"], input[type="search"] + button'),
  ];
  try {
    return await firstVisible(candidates, 'search submit control', { timeout: Math.min(timeout, 1500) });
  } catch {
    return null;
  }
}

async function textBecomesVisible(page: Page, text: string, timeout: number): Promise<boolean> {
  const deadline = Date.now() + timeout;
  const target = page.getByText(text, { exact: false }).first();
  while (Date.now() <= deadline) {
    if (await target.isVisible().catch(() => false)) {
      return true;
    }
    await delay(100);
  }
  return false;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
