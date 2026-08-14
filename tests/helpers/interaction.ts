import { expect, type BrowserContext, type Frame, type Locator, type Page, type Response } from '@playwright/test';
import { escapeRegExp, resolveLocator, type LocatorCandidateSource } from './locator';
import { dismissObstructiveOverlays } from './overlay';
import { displayTextContainsPattern, displayTextExactPattern } from './textMatching';

type ClickTextAndMaybeSwitchPageOptions = {
  timeout?: number;
  newPageTimeout?: number;
  scopeText?: string;
  allowAny?: boolean;
};

type ClickTextRoot = {
  root: Page | Frame | Locator;
  scopeName: string;
  sourceId: string;
};

type ActionOutcome = {
  actionText: string;
  completed: boolean;
  reason: string;
  responseUrls: string[];
  at: number;
};

type ExpectActionCompletedOptions = {
  actionText?: string;
  successTexts?: string[];
  timeout?: number;
};

type VisibleFailureOptions = {
  includeStandalone?: boolean;
};

const ACTION_REQUIRING_OUTCOME_PATTERN =
  /save|saved|submit|submitted|confirm|confirmed|publish|published|\u4fdd\u5b58|\u5df2\u4fdd\u5b58|\u63d0\u4ea4|\u786e\u5b9a|\u786e\u8ba4|\u53d1\u5e03|\u5b58\u8349\u7a3f/i;
const PRINT_ACTION_PATTERN =
  /print|printed|ticket.*print|issue.*print|\u6253\u5370|\u51fa\u7968|\u51fa\u7968\u5e76\u6253\u5370|\u7968\u636e\u6253\u5370/i;
const POST_LOGIN_ENTRY_ACTION_PATTERN =
  /portal|workspace|organization|tenant|\u95e8\u6237|\u5de5\u4f5c\u53f0|\u7ec4\u7ec7|\u79df\u6237/i;
const LOGIN_URL_PATTERN = /(?:^|[\/#?&])login(?:[\/?#&=.]|$)/i;
const FAILURE_TEXT_PATTERN =
  /failed|failure|error|invalid|try again|\u5931\u8d25|\u9519\u8bef|\u7cfb\u7edf\u5f02\u5e38|\u670d\u52a1\u5f02\u5e38|\u7f51\u7edc\u5f02\u5e38|\u63a5\u53e3\u5f02\u5e38|\u8bf7\u6c42\u5f02\u5e38|\u64cd\u4f5c\u5f02\u5e38|\u63d0\u4ea4\u5f02\u5e38|\u4fdd\u5b58\u5f02\u5e38|\u767b\u5f55\u5f02\u5e38|\u5fc5\u586b|\u4e0d\u80fd\u4e3a\u7a7a|\u65e0\u6548|\u8bf7\u91cd\u8bd5|\u91cd\u8bd5/i;
const STRICT_FAILURE_TEXT_PATTERN =
  /^(?=.{1,160}$).*(failed|failure|error|invalid|try again|\u5931\u8d25|\u9519\u8bef|\u7cfb\u7edf\u5f02\u5e38|\u670d\u52a1\u5f02\u5e38|\u7f51\u7edc\u5f02\u5e38|\u63a5\u53e3\u5f02\u5e38|\u8bf7\u6c42\u5f02\u5e38|\u64cd\u4f5c\u5f02\u5e38|\u63d0\u4ea4\u5f02\u5e38|\u4fdd\u5b58\u5f02\u5e38|\u767b\u5f55\u5f02\u5e38|\u5fc5\u586b|\u4e0d\u80fd\u4e3a\u7a7a|\u65e0\u6548|\u8bf7\u91cd\u8bd5|\u91cd\u8bd5).*$/i;
const ACTION_FEEDBACK_SELECTOR = [
  '[role="alert"]',
  '[role="status"]',
  '[aria-live="assertive"]',
  '[aria-live="polite"]',
  '.el-message',
  '.el-message-box',
  '.el-notification',
  '.el-alert',
  '.el-form-item__error',
  '.ant-message',
  '.ant-message-notice',
  '.ant-notification',
  '.ant-alert',
  '.ivu-message',
  '.ivu-notice',
  '.n-message',
  '.arco-message',
  '.t-message',
  '.van-toast',
  '.toast',
  '.notification',
].join(', ');
const DEFAULT_SUCCESS_TEXTS = [
  '保存成功',
  '已保存',
  '提交成功',
  '操作成功',
  '成功',
  'Saved',
  'Success',
  'Done',
];

const recentActionOutcomes = new WeakMap<Page, ActionOutcome>();
const PRINT_TRAP_SCRIPT = String.raw`
(() => {
  const root = window;
  const recordPrint = (targetWin) => {
    try {
      targetWin.__playwrightPrintCalls = Number(targetWin.__playwrightPrintCalls || 0) + 1;
      targetWin.dispatchEvent(new CustomEvent('playwright-print-called', {
        detail: { calls: targetWin.__playwrightPrintCalls },
      }));
    } catch {}
    try {
      if (targetWin !== root) {
        root.__playwrightPrintCalls = Number(root.__playwrightPrintCalls || 0) + 1;
        root.dispatchEvent(new CustomEvent('playwright-print-called', {
          detail: { calls: root.__playwrightPrintCalls },
        }));
      }
    } catch {}
  };

  const installOn = (targetWin) => {
    try {
      if (!targetWin || targetWin.__playwrightPrintTrapInstalled) {
        return;
      }
      targetWin.__playwrightPrintTrapInstalled = true;
      targetWin.__playwrightPrintCalls = Number(targetWin.__playwrightPrintCalls || 0);
      targetWin.__playwrightOriginalPrint =
        typeof targetWin.print === 'function' ? targetWin.print.bind(targetWin) : undefined;
      const interceptedPrint = () => {
        recordPrint(targetWin);
      };
      try {
        Object.defineProperty(targetWin, 'print', {
          configurable: true,
          enumerable: true,
          writable: true,
          value: interceptedPrint,
        });
      } catch {
        targetWin.print = interceptedPrint;
      }
      try {
        targetWin.addEventListener('beforeprint', interceptedPrint, { capture: true });
      } catch {}
      try {
        const doc = targetWin.document;
        if (doc && typeof doc.execCommand === 'function' && !doc.__playwrightPrintExecCommandTrapInstalled) {
          doc.__playwrightPrintExecCommandTrapInstalled = true;
          const originalExecCommand = doc.execCommand.bind(doc);
          doc.__playwrightOriginalExecCommand = originalExecCommand;
          doc.execCommand = (command, ...args) => {
            if (String(command || '').trim().toLowerCase() === 'print') {
              recordPrint(targetWin);
              return true;
            }
            return originalExecCommand(command, ...args);
          };
        }
      } catch {}
    } catch {}
  };

  installOn(root);

  try {
    if (!root.__playwrightOpenTrapInstalled && typeof root.open === 'function') {
      root.__playwrightOpenTrapInstalled = true;
      const originalOpen = root.open.bind(root);
      root.__playwrightOriginalOpen = originalOpen;
      root.open = (...args) => {
        const child = originalOpen(...args);
        if (child) {
          installOn(child);
          setTimeout(() => installOn(child), 0);
          setTimeout(() => installOn(child), 50);
          setTimeout(() => installOn(child), 250);
          setTimeout(() => installOn(child), 1000);
        }
        return child;
      };
    }
  } catch {}
})();
`;

export async function clickTextAndMaybeSwitchPage(
  page: Page,
  text: string,
  options: ClickTextAndMaybeSwitchPageOptions = {},
): Promise<Page> {
  const timeout = options.timeout ?? 30000;
  const newPageTimeout = options.newPageTimeout ?? 8000;
  const scopeText = options.scopeText?.trim();
  if (options.scopeText !== undefined && !scopeText) {
    throw new Error('clickTextAndMaybeSwitchPage scopeText must be non-empty when provided.');
  }
  if (options.allowAny && !scopeText) {
    throw new Error('clickTextAndMaybeSwitchPage allowAny=true requires scopeText.');
  }
  const printAction = PRINT_ACTION_PATTERN.test(text);
  const printMode = runnerPrintMode();
  const interceptPrint = printMode === 'intercept';

  await dismissObstructiveOverlays(page);
  if (interceptPrint) {
    await installPrintTrap(page);
  }
  const textPattern = flexibleTextPattern(text);
  const roots = await clickTextRoots(page, scopeText, text, timeout);
  const exactActionPattern = exactTextPattern(text);
  const target = await resolveLocator(
    roots.flatMap(({ root, scopeName, sourceId }): LocatorCandidateSource[] => {
      const displayExactPattern = displayTextExactPattern(text);
      const exactText = root.getByText(displayExactPattern);
      const exactCandidates = [
        candidate(root.getByRole('button', { name: displayExactPattern }), 'button+display-exact-name', 'button', true, scopeName, sourceId),
        candidate(root.getByRole('link', { name: displayExactPattern }), 'link+display-exact-name', 'link', true, scopeName, sourceId),
        candidate(root.getByRole('tab', { name: displayExactPattern }), 'tab+display-exact-name', 'tab', true, scopeName, sourceId),
        candidate(exactText, 'exact-text', undefined, true, scopeName, sourceId),
        candidate(
          exactText.locator(
            'xpath=ancestor-or-self::*[self::button or self::a or self::label or @role="button" or @role="link" or @role="tab"][1]',
          ),
          'exact-text-clickable-ancestor',
          'button',
          true,
          scopeName,
          sourceId,
        ),
      ];
      if (options.allowAny) {
        return [
          candidate(
            root
              .locator('button, a[href], label, [role="button"], [role="link"], [role="tab"]')
              .filter({ hasText: exactActionPattern }),
            'scoped-action+exact-text-dom-order',
            undefined,
            true,
            scopeName,
            sourceId,
          ),
          ...exactCandidates,
        ];
      }
      return [
        ...exactCandidates,
        candidate(root.getByRole('button', { name: textPattern }), 'button+fuzzy-name', 'button', false, scopeName, sourceId),
        candidate(root.getByRole('link', { name: textPattern }), 'link+fuzzy-name', 'link', false, scopeName, sourceId),
        candidate(root.getByRole('tab', { name: textPattern }), 'tab+fuzzy-name', 'tab', false, scopeName, sourceId),
      ];
    }),
    {
      timeout,
      allowEquivalentCandidates: options.allowAny === true,
      failureStage: 'click_text_and_maybe_switch_page',
      semanticTarget: {
        type: 'fallback-text-action',
        name: text,
        ...(scopeText ? { scopeText } : {}),
        ...(options.allowAny ? { allowAny: true } : {}),
      },
      currentUrl: page.url(),
      recommendedRepair: 'use_more_specific_helper_role_scope_or_testid',
    },
  );
  const targetRole = await target.getAttribute('role').catch(() => null);
  const targetTag = await target.evaluate((node) => node.tagName).catch(() => '');
  if (targetRole === 'button' || targetTag === 'BUTTON') {
    await expect(target, `button "${text}" should be enabled before click`).toBeEnabled({ timeout });
  }

  const responseUrls: string[] = [];
  const responseListener = (response: Response) => {
    const request = response.request();
    if (!isMutationResponseCandidate(response)) {
      return;
    }
    responseUrls.push(response.url());
  };
  page.on('response', responseListener);

  let beforeUrl = page.url();
  try {
    const popupPromise = page.waitForEvent('popup', { timeout: newPageTimeout }).catch(() => null);
    const contextPagePromise = page.context().waitForEvent('page', { timeout: newPageTimeout }).catch(() => null);
    const printPromise = interceptPrint
      ? waitForPrintSignal(page.context(), printAction ? Math.min(timeout, 10000) : 1500).catch(() => false)
      : Promise.resolve(false);
    beforeUrl = page.url();

    const firstAttemptTimeout = Math.min(timeout, 3000);
    const retryTimeout = Math.min(timeout, 10000);
    try {
      await target.click({ timeout: firstAttemptTimeout });
    } catch {
      await dismissObstructiveOverlays(page);
      await target.click({ timeout: retryTimeout });
    }

    if (!printAction) {
      await waitForActionOutcomeSignal(page, text, beforeUrl, responseUrls, Math.min(timeout, 10000));
    }

    const newPage = await Promise.race([
      popupPromise,
      contextPagePromise,
      delay(newPageTimeout).then(() => null),
    ]);
    const activePage = newPage && !newPage.isClosed() ? newPage : page;

    if (printAction && printMode === 'cancel') {
      if (activePage !== page) {
        await activePage.waitForLoadState('domcontentloaded', { timeout: Math.min(timeout, 5000) }).catch(() => undefined);
        await activePage.bringToFront().catch(() => undefined);
        const closed = await closePrintPopupFallback(activePage);
        rememberActionOutcome(
          page,
          text,
          closed
            ? 'print preview opened and was cancelled to avoid saving or printing'
            : 'print preview opened but could not be cancelled automatically',
          responseUrls,
        );
        await page.bringToFront().catch(() => undefined);
        await dismissObstructiveOverlays(page);
        return page;
      }

      rememberActionOutcome(page, text, 'print action triggered with cancel print mode', responseUrls);
      await dismissObstructiveOverlays(page);
      return page;
    }

    if (activePage !== page) {
      rememberActionOutcome(activePage, text, 'new page opened after action', responseUrls);
      if (interceptPrint) {
        await installPrintTrap(activePage);
      }
      await activePage.waitForLoadState('domcontentloaded', { timeout }).catch(() => undefined);
      await activePage.waitForLoadState('networkidle', { timeout: Math.min(timeout, 10000) }).catch(() => undefined);
      await activePage.bringToFront().catch(() => undefined);
    }

    if (POST_LOGIN_ENTRY_ACTION_PATTERN.test(text) && LOGIN_URL_PATTERN.test(beforeUrl)) {
      await waitForPostLoginEntryTransition(activePage, beforeUrl, timeout);
    }

    const passivePrintSignal = interceptPrint
      ? (await hasPrintSignalOnContext(activePage.context())) || (await printPromise)
      : false;
    if (interceptPrint && (printAction || passivePrintSignal)) {
      await installPrintTrap(activePage);
      const printWasIntercepted =
        passivePrintSignal ||
        (await hasPrintSignal(activePage)) ||
        (activePage !== page
          ? await waitForPrintSignal(activePage.context(), Math.min(newPageTimeout, 3000)).catch(() => false)
          : false) ||
        (printAction ? await printPromise : false);
      if (printWasIntercepted) {
        if (printAction && activePage !== page) {
          await activePage.close().catch(() => undefined);
          await page.bringToFront().catch(() => undefined);
          rememberActionOutcome(
            page,
            text,
            'window.print was intercepted and the print preview page was closed',
            responseUrls,
          );
          await dismissObstructiveOverlays(page);
          return page;
        }
        rememberActionOutcome(activePage, text, 'window.print was intercepted before Chrome print preview opened', responseUrls);
      }
    }

    await dismissObstructiveOverlays(activePage);
    return activePage;
  } finally {
    page.off('response', responseListener);
  }
}

async function waitForPostLoginEntryTransition(page: Page, loginUrl: string, timeout: number): Promise<void> {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const currentUrl = page.url();
    if (currentUrl !== loginUrl && !LOGIN_URL_PATTERN.test(currentUrl)) {
      return;
    }
    await delay(200);
  }
  throw new Error(`Portal/workspace selection did not leave the login URL within ${timeout}ms.`);
}

async function clickTextRoots(
  page: Page,
  scopeText: string | undefined,
  actionText: string,
  timeout: number,
): Promise<ClickTextRoot[]> {
  const pageRoots: ClickTextRoot[] = [
    { root: page, scopeName: 'page', sourceId: 'page' },
    ...page.frames()
      .filter((frame) => frame !== page.mainFrame())
      .map((frame, index) => ({
        root: frame,
        scopeName: `frame:${frame.url()}`,
        sourceId: `frame-${index + 1}`,
      })),
  ];
  if (!scopeText) {
    return pageRoots;
  }

  const semanticScope = await resolveLocator(
    pageRoots.flatMap(({ root, scopeName, sourceId }): LocatorCandidateSource[] => {
      const scopePattern = displayTextExactPattern(scopeText);
      const exactLabel = root.getByText(scopePattern);
      const actionTextLiteral = xpathLiteral(actionText.replace(/\s+/g, ' ').trim());
      const nearestSemanticAncestor = exactLabel.locator(
        `xpath=ancestor-or-self::*[
          self::section or self::article or @role="region" or @role="list" or @role="group" or
          contains(concat(" ", normalize-space(@class), " "), " card ") or
          contains(concat(" ", normalize-space(@class), " "), " panel ") or
          (self::div and descendant-or-self::*[
            (self::button or self::a or self::label or @role="button" or @role="link" or @role="tab") and
            normalize-space(.)=${actionTextLiteral}
          ])
        ][1]`,
      );
      return [
        candidate(root.getByRole('region', { name: scopePattern }), 'scope-region+display-exact-name', 'region', true, scopeName, sourceId),
        candidate(root.getByRole('list', { name: scopePattern }), 'scope-list+display-exact-name', 'list', true, scopeName, sourceId),
        candidate(root.getByRole('group', { name: scopePattern }), 'scope-group+display-exact-name', 'group', true, scopeName, sourceId),
        candidate(nearestSemanticAncestor, 'scope-label+semantic-ancestor', undefined, true, scopeName, sourceId),
      ];
    }),
    {
      timeout,
      failureStage: 'click_text_scope',
      semanticTarget: { type: 'semantic-region', name: scopeText },
      currentUrl: page.url(),
      recommendedRepair: 'use_unique_observed_scope_text',
    },
  );
  return [
    {
      root: semanticScope,
      scopeName: `semantic-region:${scopeText}`,
      sourceId: `semantic-region:${scopeText}`,
    },
  ];
}

function candidate(
  locator: Locator,
  strategy: string,
  preferredRole: string | undefined,
  exact: boolean,
  scope: string,
  sourceId: string,
): LocatorCandidateSource {
  return { locator, strategy, preferredRole, exact, scope, sourceId };
}

type RunnerPrintMode = 'intercept' | 'cancel' | 'real';

function runnerPrintMode(): RunnerPrintMode {
  const configured = (process.env.RUNNER_PRINT_MODE || '').trim().toLowerCase();
  if (configured === 'intercept' || configured === 'cancel' || configured === 'real') {
    return configured;
  }
  if (process.env.RUNNER_REAL_PRINT === 'true') {
    return 'cancel';
  }
  if (/^(0|false|no|off)$/i.test(process.env.RUNNER_INTERCEPT_PRINT || '')) {
    return 'cancel';
  }
  return 'intercept';
}

async function closePrintPopupFallback(page: Page): Promise<boolean> {
  await delay(printPopupFallbackDelayMs());
  await page.keyboard.press('Escape').catch(() => undefined);
  await delay(250);
  if (page.isClosed()) {
    return true;
  }

  await Promise.race([
    page.close({ runBeforeUnload: true }).catch(() => undefined),
    delay(3000),
  ]);
  return page.isClosed();
}

function printPopupFallbackDelayMs(): number {
  const parsed = Number(process.env.RUNNER_PRINT_POPUP_FALLBACK_DELAY_MS || 1500);
  if (!Number.isFinite(parsed)) {
    return 1500;
  }
  return Math.max(0, Math.min(10000, parsed));
}

function flexibleTextPattern(value: string): RegExp {
  const compact = value.replace(/\s+/g, '').trim();
  if (!compact) {
    return new RegExp(escapeRegExp(value));
  }
  return new RegExp(compact.split('').map(escapeRegExp).join('\\s*'), 'i');
}

function exactTextPattern(value: string): RegExp {
  return displayTextExactPattern(value);
}

function xpathLiteral(value: string): string {
  if (!value.includes("'")) {
    return `'${value}'`;
  }
  if (!value.includes('"')) {
    return `"${value}"`;
  }
  const parts = value.split("'").map((part) => `'${part}'`);
  return `concat(${parts.join(', "\'", ')})`;
}

async function installPrintTrap(page: Page): Promise<void> {
  await page.context().addInitScript({ content: PRINT_TRAP_SCRIPT }).catch(() => undefined);
  await page.addInitScript({ content: PRINT_TRAP_SCRIPT }).catch(() => undefined);
  await page.evaluate(PRINT_TRAP_SCRIPT).catch(() => undefined);
}

async function hasPrintSignal(page: Page): Promise<boolean> {
  return page
    .evaluate(() => Number((window as any).__playwrightPrintCalls || 0) > 0)
    .catch(() => false);
}

async function hasPrintSignalOnContext(context: BrowserContext): Promise<boolean> {
  for (const candidate of context.pages()) {
    if (candidate.isClosed()) {
      continue;
    }
    if (await hasPrintSignal(candidate)) {
      return true;
    }
  }
  return false;
}

async function waitForPrintSignal(context: BrowserContext, timeout: number): Promise<boolean> {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    if (await hasPrintSignalOnContext(context)) {
      return true;
    }
    await delay(100);
  }
  return false;
}

export async function expectActionCompleted(
  page: Page,
  options: ExpectActionCompletedOptions = {},
): Promise<void> {
  const timeout = options.timeout ?? 10000;
  const successTexts = options.successTexts?.length ? options.successTexts : DEFAULT_SUCCESS_TEXTS;
  const successPattern = new RegExp(successTexts.map((text) => displayTextContainsPattern(text).source).join('|'), 'iu');

  const feedbackFailureText = await visibleActionFailureText(page, 250, { includeStandalone: false });
  if (feedbackFailureText) {
    throwActionFailure(feedbackFailureText);
  }

  if (actionOutcomeMatches(recentActionOutcomes.get(page), options)) {
    return;
  }

  if (await hasVisibleSuccess(page, successPattern, Math.min(timeout, 3000))) {
    return;
  }

  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const failureText = await visibleActionFailureText(page, 100, { includeStandalone: false });
    if (failureText) {
      throwActionFailure(failureText);
    }
    if (actionOutcomeMatches(recentActionOutcomes.get(page), options)) {
      return;
    }
    if (await hasVisibleSuccess(page, successPattern, 250)) {
      return;
    }
    await delay(250);
  }

  await expectNoVisibleFailure(page, 1000);
  await expect(page.getByText(successPattern).first()).toBeVisible({ timeout: 1000 });
}

async function waitForActionOutcomeSignal(
  page: Page,
  actionText: string,
  beforeUrl: string,
  responseUrls: string[],
  timeout: number,
): Promise<void> {
  if (!ACTION_REQUIRING_OUTCOME_PATTERN.test(actionText)) {
    return;
  }

  const successPattern = new RegExp(DEFAULT_SUCCESS_TEXTS.map((text) => displayTextContainsPattern(text).source).join('|'), 'iu');
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const failureText = await visibleActionFailureText(page, 100, { includeStandalone: false });
    if (failureText) {
      throwActionFailure(failureText);
    }

    if (page.url() !== beforeUrl) {
      rememberActionOutcome(page, actionText, 'url changed after action', responseUrls);
      return;
    }

    if (await hasVisibleSuccess(page, successPattern, 100)) {
      rememberActionOutcome(page, actionText, 'success text became visible', responseUrls);
      return;
    }

    if (responseUrls.length > 0) {
      await page.waitForLoadState('networkidle', { timeout: 1500 }).catch(() => undefined);
      const settledFailureText = await visibleActionFailureText(page, 300, { includeStandalone: false });
      if (settledFailureText) {
        throwActionFailure(settledFailureText);
      }
      rememberActionOutcome(page, actionText, 'mutation request completed with 2xx/3xx response', responseUrls);
      return;
    }

    await delay(250);
  }
}

async function expectNoVisibleFailure(page: Page, timeout: number): Promise<void> {
  const failureText = await visibleActionFailureText(page, timeout);
  if (failureText) {
    throwActionFailure(failureText);
  }
}

function actionOutcomeMatches(outcome: ActionOutcome | undefined, options: ExpectActionCompletedOptions): boolean {
  return Boolean(outcome?.completed && (!options.actionText || outcome.actionText === options.actionText));
}

async function hasVisibleSuccess(page: Page, successPattern: RegExp, timeout: number): Promise<boolean> {
  return page
    .getByText(successPattern)
    .first()
    .isVisible({ timeout })
    .catch(() => false);
}

async function visibleActionFailureText(
  page: Page,
  timeout: number,
  options: VisibleFailureOptions = {},
): Promise<string | null> {
  const feedbackFailure = page.locator(ACTION_FEEDBACK_SELECTOR).filter({ hasText: FAILURE_TEXT_PATTERN }).first();
  if (await feedbackFailure.isVisible({ timeout }).catch(() => false)) {
    return locatorText(feedbackFailure);
  }

  if (options.includeStandalone === false) {
    return null;
  }

  const standaloneFailure = page.getByText(STRICT_FAILURE_TEXT_PATTERN).first();
  if (await standaloneFailure.isVisible({ timeout: 100 }).catch(() => false)) {
    return locatorText(standaloneFailure);
  }

  return null;
}

async function locatorText(locator: Locator): Promise<string> {
  const text = (await locator.textContent({ timeout: 500 }).catch(() => '')) || '';
  const normalized = text.replace(/\s+/g, ' ').trim();
  return normalized.length > 180 ? `${normalized.slice(0, 177)}...` : normalized;
}

function throwActionFailure(failureText: string): never {
  throw new Error(`Action produced a visible failure or validation message: ${failureText || '(text unavailable)'}`);
}

function rememberActionOutcome(page: Page, actionText: string, reason: string, responseUrls: string[]): void {
  recentActionOutcomes.set(page, {
    actionText,
    completed: true,
    reason,
    responseUrls: [...responseUrls],
    at: Date.now(),
  });
  if (/print|打印|出票/.test(reason)) {
    console.info(
      `[AGENT_PRINT_INTERCEPT] ${JSON.stringify({ actionText, reason })}`,
    );
  }
}

function isMutationResponseCandidate(response: Response): boolean {
  const request = response.request();
  const status = response.status();
  if (status < 200 || status >= 400) {
    return false;
  }
  if (!/^(POST|PUT|PATCH|DELETE)$/i.test(request.method())) {
    return false;
  }
  return !/analytics|telemetry|beacon|metrics|countly|stats|track|tracking|log/i.test(response.url());
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
