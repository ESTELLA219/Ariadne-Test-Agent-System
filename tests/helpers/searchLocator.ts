import type { Locator, Page } from '@playwright/test';
import { throwStructuredFailure } from './diagnostics';
import { firstVisible } from './locator';
import { dismissObstructiveOverlays } from './overlay';
import { displayTextContainsPattern } from './textMatching';

type SearchByLabelOptions = {
  label: string;
  value: string;
  expectedResult?: string;
  timeout?: number;
};

type SearchCandidate = {
  index: number;
  score: number;
  summary: string;
};

const EDITABLE_FIELD_SELECTOR = [
  'input:not([type="hidden"]):not([type="password"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="submit"]):not([type="button"]):not([type="reset"])',
  'textarea',
  '[role="searchbox"]',
  '[contenteditable="true"]',
].join(', ');

export async function searchByLabel(page: Page, options: SearchByLabelOptions): Promise<void> {
  const timeout = options.timeout ?? 30000;
  const labelPattern = displayTextContainsPattern(options.label);
  await dismissObstructiveOverlays(page);

  const field = await findStableSearchField(page, labelPattern, options.label, timeout);
  await field.fill(options.value, { timeout });
  const actualValue = await editableValue(field);
  if (actualValue !== options.value) {
    throwStructuredFailure({
      failure_type: 'POSTCONDITION_FAILED',
      failure_stage: 'search_fill',
      message: `筛选字段“${options.label}”没有保留要求输入的值。预期“${options.value}”，实际“${actualValue}”。`,
      semantic_target: { field: options.label, expected_value: options.value, actual_value: actualValue },
      recommended_repair: 'verify_the_field_locator_and_preserve_the_required_business_value',
      current_url: page.url(),
    });
  }

  if (!options.expectedResult && await textBecomesVisible(page, options.value, Math.min(timeout, 1500))) {
    return;
  }

  const submit = await findVisibleSubmitControl(page, field, timeout);
  if (submit) {
    await submit.click({ timeout: Math.min(timeout, 10000) });
  } else {
    await field.press('Enter', { timeout: Math.min(timeout, 10000) });
  }

  if (
    options.expectedResult
    && !await textBecomesVisible(page, options.expectedResult, timeout)
  ) {
    throwStructuredFailure({
      failure_type: 'POSTCONDITION_FAILED',
      failure_stage: 'search_result',
      message: `已在“${options.label}”中输入并提交“${options.value}”，但结果区域未出现同一业务值“${options.expectedResult}”。`,
      semantic_target: {
        field: options.label,
        input_value: options.value,
        expected_result: options.expectedResult,
      },
      recommended_repair: 'check_test_data_exists_then_verify_the_filter_or_site_result',
      current_url: page.url(),
    });
  }
}

async function editableValue(field: Locator): Promise<string> {
  try {
    return await field.inputValue();
  } catch {
    return field.evaluate((element) => {
      if (element instanceof HTMLElement && element.isContentEditable) {
        return element.textContent ?? '';
      }
      return '';
    });
  }
}
export async function findStableSearchField(
  page: Page,
  labelPattern: RegExp,
  observedLabel: string,
  timeout: number,
): Promise<Locator> {
  const deadline = Date.now() + timeout;
  const exactCandidates = [
    page.getByRole('searchbox', { name: labelPattern }),
    page.getByRole('textbox', { name: labelPattern }),
    page.getByLabel(labelPattern),
    page.getByPlaceholder(labelPattern),
  ];

  while (Date.now() <= deadline) {
    const exact = await firstUniqueVisibleEditable(exactCandidates);
    if (exact) {
      return exact;
    }

    const inferred = await inferStableSearchField(page);
    if (inferred) {
      return inferred;
    }
    await delay(200);
  }

  throw new Error(
    `\u672a\u627e\u5230\u53ef\u7a33\u5b9a\u8bc6\u522b\u7684\u641c\u7d22\u6846\uff08Planner \u8bb0\u5f55\u7684\u540d\u79f0\u53ef\u80fd\u5df2\u52a8\u6001\u53d8\u5316\uff09: "${observedLabel}". ` +
      'Runner checked stable labels, searchbox/type=search, query-like name/id, search forms, ' +
      'and related search controls, but no unique high-confidence candidate was found.',
  );
}

async function firstUniqueVisibleEditable(candidates: Locator[]): Promise<Locator | null> {
  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    const visibleEditable: Locator[] = [];
    for (let index = 0; index < count; index += 1) {
      const candidate = locator.nth(index);
      const visible = await candidate.isVisible().catch(() => false);
      const editable = visible && (await candidate.isEditable().catch(() => false));
      if (editable) {
        visibleEditable.push(candidate);
      }
    }
    if (visibleEditable.length === 1) {
      return visibleEditable[0];
    }
  }
  return null;
}

async function inferStableSearchField(page: Page): Promise<Locator | null> {
  const fields = page.locator(EDITABLE_FIELD_SELECTOR);
  const candidates = await fields.evaluateAll((elements): SearchCandidate[] => {
    const searchSemantic = /search|query|keyword|find|lookup|filter|\u641c\u7d22|\u67e5\u8be2|\u68c0\u7d22|\u5173\u952e\u8bcd|\u7b5b\u9009/i;
    const queryKey = /^(?:q|query|queries|keyword|keywords|search|searchterm|search_term|wd|kw)$/i;
    const sensitiveSemantic =
      /password|passwd|username|user-name|account|email|phone|mobile|login|sign-in|\u5bc6\u7801|\u53e3\u4ee4|\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u624b\u673a|\u767b\u5f55|\u767b\u9646/i;

    const normalizedText = (value: unknown): string => String(value ?? '').replace(/\s+/g, ' ').trim();
    const visible = (element: Element): boolean => {
      if (!(element instanceof HTMLElement)) {
        return false;
      }
      const style = window.getComputedStyle(element);
      const rect = element.getBoundingClientRect();
      return (
        style.display !== 'none' &&
        style.visibility !== 'hidden' &&
        Number(style.opacity || '1') > 0 &&
        rect.width > 0 &&
        rect.height > 0
      );
    };

    const visibleElements = elements.filter(visible);
    return elements.map((element, index) => {
      if (!(element instanceof HTMLElement) || !visible(element)) {
        return { index, score: Number.NEGATIVE_INFINITY, summary: 'hidden' };
      }

      const input = element instanceof HTMLInputElement ? element : null;
      const textarea = element instanceof HTMLTextAreaElement ? element : null;
      const form = element.closest('form');
      const nearbyContainer = form ?? element.parentElement?.parentElement ?? element.parentElement;
      const role = normalizedText(element.getAttribute('role')).toLowerCase();
      const type = normalizedText(input?.type).toLowerCase();
      const name = normalizedText(element.getAttribute('name'));
      const id = normalizedText(element.id);
      const placeholder = normalizedText(element.getAttribute('placeholder'));
      const ariaLabel = normalizedText(element.getAttribute('aria-label'));
      const title = normalizedText(element.getAttribute('title'));
      const autocomplete = normalizedText(element.getAttribute('autocomplete'));
      const labelText = normalizedText(
        input?.labels ? Array.from(input.labels).map((label) => label.textContent ?? '').join(' ') :
        textarea?.labels ? Array.from(textarea.labels).map((label) => label.textContent ?? '').join(' ') : '',
      );
      const formRole = normalizedText(form?.getAttribute('role')).toLowerCase();
      const formAction = normalizedText(form?.getAttribute('action'));
      const nearbyControls = nearbyContainer
        ? Array.from(nearbyContainer.querySelectorAll('button, input[type="submit"], [role="button"]'))
            .filter(visible)
            .map((control) =>
              normalizedText(
                [
                  control.textContent,
                  control.getAttribute('aria-label'),
                  control.getAttribute('title'),
                  control.getAttribute('value'),
                ].join(' '),
              ),
            )
            .join(' ')
        : '';

      let score = 0;
      const reasons: string[] = [];
      const add = (points: number, reason: string): void => {
        score += points;
        reasons.push(reason);
      };

      if (role === 'searchbox') add(120, 'role=searchbox');
      if (type === 'search') add(110, 'type=search');
      if (queryKey.test(name)) add(95, 'query-like name');
      if (queryKey.test(id)) add(85, 'query-like id');
      if (searchSemantic.test(`${name} ${id}`)) add(70, 'semantic name/id');
      if (searchSemantic.test(`${placeholder} ${ariaLabel} ${title} ${labelText}`)) {
        add(55, 'semantic label/placeholder');
      }
      if (formRole === 'search') add(70, 'search form role');
      if (searchSemantic.test(formAction)) add(55, 'search form action');
      if (searchSemantic.test(nearbyControls)) add(45, 'nearby search control');

      const sensitiveText = `${name} ${id} ${placeholder} ${ariaLabel} ${title} ${labelText} ${autocomplete}`;
      if (sensitiveSemantic.test(sensitiveText) || type === 'email' || type === 'tel') {
        add(-180, 'credential/login signal');
      }
      if (visibleElements.length === 1 && score >= 45) {
        add(10, 'only visible editable candidate');
      }

      return {
        index,
        score,
        summary: reasons.join(', ') || 'no stable search signal',
      };
    });
  });

  const ranked = candidates
    .filter((candidate) => Number.isFinite(candidate.score) && candidate.score >= 45)
    .sort((left, right) => right.score - left.score);
  if (ranked.length === 0) {
    return null;
  }

  const best = ranked[0];
  const runnerUp = ranked[1];
  if (runnerUp && best.score - runnerUp.score < 15) {
    return null;
  }
  return fields.nth(best.index);
}

async function findVisibleSubmitControl(page: Page, field: Locator, timeout: number): Promise<Locator | null> {
  const searchButton = /search|query|find|\u67e5\s*\u8be2|\u641c\s*\u7d22|\u68c0\s*\u7d22/i;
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
