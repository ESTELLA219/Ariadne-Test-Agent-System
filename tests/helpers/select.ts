import type { Locator, Page } from '@playwright/test';
import { escapeRegExp, firstVisible } from './locator';
import { throwStructuredFailure } from './diagnostics';
import { dismissObstructiveOverlays } from './overlay';

type SelectOptionByLabelOptions = {
  label: string;
  option: string;
  timeout?: number;
};

const FIELD_CONTAINER_SELECTOR = [
  '.el-form-item',
  '.ant-form-item',
  '.arco-form-item',
  '.n-form-item',
  '.t-form__item',
  '.ivu-form-item',
  '.van-field',
  '.form-item',
  '[class*="form-item" i]',
  '[class*="formItem" i]',
  '[class*="field" i]',
].join(', ');

const SELECT_TRIGGER_SELECTOR = [
  'select',
  '[role="combobox"]',
  '[aria-haspopup="listbox"]',
  '.el-select',
  '.el-select__wrapper',
  '.el-input',
  '.ant-select',
  '.ant-select-selector',
  '.arco-select',
  '.arco-select-view',
  '.n-select',
  '.n-base-selection',
  '.t-select',
  '.ivu-select',
  '.van-dropdown-menu',
  '.select',
  'input[readonly]',
].join(', ');

const DROPDOWN_PANEL_SELECTOR = [
  '[role="listbox"]',
  '.el-select-dropdown',
  '.el-popper',
  '.ant-select-dropdown',
  '.arco-select-popup',
  '.n-select-menu',
  '.t-select__dropdown',
  '.ivu-select-dropdown',
  '.van-dropdown-item',
  '.select-dropdown',
  '[class*="select" i][class*="dropdown" i]',
  '[class*="dropdown" i]',
].join(', ');

const OPTION_SELECTOR = [
  '[role="option"]',
  '.el-select-dropdown__item',
  '.ant-select-item-option',
  '.arco-select-option',
  '.n-base-select-option',
  '.t-select-option',
  '.ivu-select-item',
  '.van-dropdown-item__option',
  '.select-option',
  '[class*="option" i]',
].join(', ');

export async function selectOptionByLabel(page: Page, options: SelectOptionByLabelOptions): Promise<void> {
  const label = options.label.trim();
  const option = options.option.trim();
  const timeout = options.timeout ?? 30000;
  if (!label || !option) {
    throw new Error('selectOptionByLabel requires non-empty label and option.');
  }

  await dismissObstructiveOverlays(page);
  if (await tryNativeSelect(page, label, option, timeout)) {
    return;
  }

  let trigger: Locator;
  try {
    trigger = await findSelectTrigger(page, label, timeout);
  } catch (error) {
    throwStructuredFailure({
      failure_type: 'LOCATOR_NOT_FOUND',
      failure_stage: 'select_option_by_label',
      message: `Could not find a visible select control associated with label "${label}".`,
      semantic_target: { type: 'select-field', label, option },
      original_strategy: {
        candidates: ['label', 'named-combobox', 'field-container', 'nearby-combobox'],
        selection: 'visible-label-associated-control',
      },
      candidate_count: 0,
      visible_count: 0,
      current_url: page.url(),
      recommended_repair: 'inspect_label_and_nearest_combobox_relationship',
    });
    throw error;
  }
  await clickWithOverlayRetry(page, trigger, timeout);
  await page.waitForTimeout(150);

  const optionLocator = await findOptionLocator(page, option, timeout);
  await clickWithOverlayRetry(page, optionLocator, timeout);
  await page.waitForTimeout(200);
}

async function tryNativeSelect(page: Page, label: string, option: string, timeout: number): Promise<boolean> {
  const labelPattern = flexibleTextPattern(label);
  const candidates: Locator[] = [
    page.getByLabel(labelPattern),
    page.getByRole('combobox', { name: labelPattern }),
  ];

  const containers = page.locator(FIELD_CONTAINER_SELECTOR).filter({ hasText: labelPattern });
  const containerCount = await containers.count().catch(() => 0);
  for (let index = 0; index < Math.min(containerCount, 30); index += 1) {
    candidates.push(containers.nth(index).locator('select'));
  }

  candidates.push(...nearbyLabeledSelectControls(page, labelPattern));

  for (const candidate of candidates) {
    const count = await candidate.count().catch(() => 0);
    for (let index = 0; index < Math.min(count, 10); index += 1) {
      const select = candidate.nth(index);
      const isSelect = await select
        .evaluate((element) => element.tagName.toLowerCase() === 'select')
        .catch(() => false);
      if (!isSelect) {
        continue;
      }
      const selected = await select
        .selectOption({ label: option }, { timeout: Math.min(timeout, 5000) })
        .then(() => true)
        .catch(async () =>
          select
            .selectOption({ value: option }, { timeout: Math.min(timeout, 5000) })
            .then(() => true)
            .catch(async () =>
              select
                .selectOption(option, { timeout: Math.min(timeout, 5000) })
                .then(() => true)
                .catch(() => false),
            ),
        );
      if (selected) {
        return true;
      }
    }
  }
  return false;
}

async function findSelectTrigger(page: Page, label: string, timeout: number): Promise<Locator> {
  const labelPattern = flexibleTextPattern(label);
  const candidates: Locator[] = [
    page.getByLabel(labelPattern),
    page.getByRole('combobox', { name: labelPattern }),
  ];

  const containers = page.locator(FIELD_CONTAINER_SELECTOR).filter({ hasText: labelPattern });
  const containerCount = await containers.count().catch(() => 0);
  for (let index = 0; index < Math.min(containerCount, 30); index += 1) {
    const container = containers.nth(index);
    candidates.push(container.getByRole('combobox'));
    candidates.push(container.locator(SELECT_TRIGGER_SELECTOR));
  }

  candidates.push(...nearbyLabeledSelectControls(page, labelPattern));

  return firstVisible(candidates, `select field "${label}"`, { timeout });
}

function nearbyLabeledSelectControls(page: Page, labelPattern: RegExp): Locator[] {
  const labels = page.getByText(labelPattern);
  const candidates: Locator[] = [];
  const maxLabels = 30;
  for (let index = 0; index < maxLabels; index += 1) {
    const label = labels.nth(index);
    candidates.push(
      label.locator(
        'xpath=ancestor-or-self::*[.//select or .//*[@role="combobox"] or .//*[@aria-haspopup="listbox"]][1]',
      ).locator(SELECT_TRIGGER_SELECTOR),
    );
    candidates.push(
      label.locator(
        'xpath=following::*[self::select or @role="combobox" or @aria-haspopup="listbox"][1]',
      ),
    );
  }
  return candidates;
}

async function findOptionLocator(page: Page, option: string, timeout: number): Promise<Locator> {
  const optionPattern = flexibleTextPattern(option);
  const candidates: Locator[] = [];
  const panels = page.locator(DROPDOWN_PANEL_SELECTOR);
  const panelCount = await panels.count().catch(() => 0);

  for (let index = 0; index < Math.min(panelCount, 40); index += 1) {
    const panel = panels.nth(index);
    if (!(await panel.isVisible().catch(() => false))) {
      continue;
    }
    candidates.push(...optionCandidates(panel, optionPattern));
  }

  candidates.push(page.getByRole('option', { name: optionPattern }));
  candidates.push(page.locator(OPTION_SELECTOR).filter({ hasText: optionPattern }));
  candidates.push(page.getByText(optionPattern));

  return firstVisible(candidates, `dropdown option "${option}"`, { timeout });
}

function optionCandidates(scope: Locator, optionPattern: RegExp): Locator[] {
  return [
    scope.getByRole('option', { name: optionPattern }),
    scope.locator(OPTION_SELECTOR).filter({ hasText: optionPattern }),
    scope.getByText(optionPattern),
  ];
}

async function clickWithOverlayRetry(page: Page, target: Locator, timeout: number): Promise<void> {
  await dismissObstructiveOverlays(page);
  const firstAttemptTimeout = Math.min(timeout, 3000);
  const retryTimeout = Math.min(timeout, 10000);
  try {
    await target.click({ timeout: firstAttemptTimeout });
  } catch {
    await dismissObstructiveOverlays(page);
    await target.click({ timeout: retryTimeout });
  }
}

function flexibleTextPattern(value: string): RegExp {
  const compact = value.replace(/\s+/g, '');
  if (!compact) {
    return new RegExp(escapeRegExp(value));
  }
  return new RegExp(compact.split('').map(escapeRegExp).join('\\s*'));
}
