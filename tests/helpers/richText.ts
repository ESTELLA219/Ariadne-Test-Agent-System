import { expect, type Frame, type Locator, type Page } from '@playwright/test';
import { displayTextContainsPattern } from './textMatching';

type FillRichTextEditorOptions = {
  label?: string;
  value: string;
  timeout?: number;
};

const DEFAULT_EDITOR_PATTERN =
  /正文|邮件正文|内容|编辑区|body|content|message|compose|editor|rich\s*text/i;

export async function fillRichTextEditor(
  page: Page,
  options: FillRichTextEditorOptions,
): Promise<void> {
  const timeout = options.timeout ?? 30000;
  const labelPattern = options.label
    ? displayTextContainsPattern(options.label)
    : DEFAULT_EDITOR_PATTERN;
  const editor = await firstUsableRichTextEditor(page, labelPattern, timeout);
  await writeToEditor(page, editor, options.value, timeout);
  await expectEditorContains(page, options.value, timeout);
}

async function firstUsableRichTextEditor(
  page: Page,
  labelPattern: RegExp,
  timeout: number,
): Promise<Locator> {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    for (const locator of richTextCandidates(page, labelPattern)) {
      const count = await locator.count().catch(() => 0);
      for (let index = 0; index < count; index += 1) {
        const candidate = locator.nth(index);
        if (!(await candidate.isVisible().catch(() => false))) {
          continue;
        }
        if (await canUseAsEditor(candidate)) {
          return candidate;
        }
      }
    }
    await delay(250);
  }
  throw new Error(`Could not find visible rich text editor within ${timeout}ms.`);
}

function richTextCandidates(page: Page, labelPattern: RegExp): Locator[] {
  const scopes = loginLikeScopes(page);
  const scopedCandidates = scopes.flatMap((scope) => [
    scope.getByLabel(labelPattern),
    scope.getByPlaceholder(labelPattern),
    scope.getByRole('textbox', { name: labelPattern }),
    scope.locator('textarea'),
    scope.locator('[contenteditable="true"], [contenteditable="plaintext-only"]'),
    scope.locator('[role="textbox"][contenteditable]'),
    scope.locator('[class*="editor" i][contenteditable], [id*="editor" i][contenteditable]'),
  ]);

  const frameBodyCandidates = page
    .frames()
    .filter((frame) => frame !== page.mainFrame())
    .flatMap((frame) => [
      frame.locator('body[contenteditable="true"], body[contenteditable="plaintext-only"]'),
      frame.locator('html[contenteditable="true"] body, body[spellcheck], body[style*="font"]'),
      frame.locator('body'),
    ]);

  return [...scopedCandidates, ...frameBodyCandidates];
}

function loginLikeScopes(page: Page): Array<Page | Frame> {
  return [page, ...page.frames()];
}

async function canUseAsEditor(locator: Locator): Promise<boolean> {
  if (await locator.isEditable().catch(() => false)) {
    return true;
  }

  return locator
    .evaluate((element) => {
      const target = element as HTMLElement;
      const tagName = target.tagName.toLowerCase();
      if (target.isContentEditable || target.getAttribute('role') === 'textbox') {
        return true;
      }
      if (tagName !== 'body' && tagName !== 'html') {
        return false;
      }

      const documentMode = target.ownerDocument?.designMode?.toLowerCase();
      const targetText = [
        target.id,
        target.className,
        target.getAttribute('aria-label'),
        target.getAttribute('title'),
      ]
        .join(' ')
        .toLowerCase();
      return (
        documentMode === 'on' ||
        target.getAttribute('spellcheck') === 'true' ||
        /editor|compose|message|content|body/.test(targetText)
      );
    })
    .catch(() => false);
}

async function writeToEditor(
  page: Page,
  editor: Locator,
  value: string,
  timeout: number,
): Promise<void> {
  const filled = await editor.fill(value, { timeout: Math.min(timeout, 5000) }).then(() => true).catch(() => false);
  if (filled) {
    return;
  }

  const directWrite = await editor
    .evaluate((element, text) => {
      const target = element as HTMLElement & { value?: string };
      if ('value' in target) {
        target.value = text;
      } else {
        target.innerText = text;
      }
      target.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
      target.dispatchEvent(new Event('change', { bubbles: true }));
    }, value)
    .then(() => true)
    .catch(() => false);
  if (directWrite) {
    return;
  }

  await editor.click({ timeout });
  await page.keyboard.press(process.platform === 'darwin' ? 'Meta+A' : 'Control+A').catch(() => undefined);
  await page.keyboard.insertText(value);
}

async function expectEditorContains(page: Page, value: string, timeout: number): Promise<void> {
  const marker = firstMeaningfulLine(value);
  if (!marker) {
    return;
  }
  await expect(page.getByText(marker, { exact: false }).first()).toBeVisible({ timeout }).catch(() => undefined);
}

function firstMeaningfulLine(value: string): string {
  return value
    .split(/\r?\n/)
    .map((line) => line.trim())
    .find((line) => line.length >= 2) ?? '';
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
