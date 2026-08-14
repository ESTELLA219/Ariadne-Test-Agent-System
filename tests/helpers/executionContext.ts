import type { Locator, Page } from '@playwright/test';
import { throwStructuredFailure, type RunnerFailureType } from './diagnostics';
import { clickTextAndMaybeSwitchPage } from './interaction';
import {
  detectVisibleLoginBlocker,
  loginWithFields,
  type LoginBlockedReason,
  type LoginWithFieldsOptions,
} from './login';
import { clickMenuItem, clickSidebarItem, expandSidebarGroup } from './menu';
import { findStableSearchField } from './searchLocator';
import { searchAndSelectResult } from './searchSelection';
import { displayTextContainsPattern, displayTextExactPattern } from './textMatching';

export type ExecutionContextRecoveryStep =
  | {
      action: 'search_and_select';
      label: string;
      value: string;
      resultText: string;
      timeout?: number;
    }
  | { action: 'click_menu_item'; text: string }
  | {
      action: 'expand_sidebar_group';
      text: string;
      preferredRole?: 'menuitem' | 'button';
      exact?: boolean;
      scope?: 'sidebar' | 'navigation' | 'page';
      expectedChild?: string;
    }
  | {
      action: 'click_sidebar_item';
      text: string;
      preferredRole?: 'menuitem' | 'link' | 'button';
      exact?: boolean;
      scope?: 'sidebar' | 'navigation' | 'page';
      parentName?: string;
      expectedUrlContains?: string;
      expectedText?: string;
    }
  | { action: 'click_text'; text: string };

export type ExecutionContextGuardOptions = {
  action: 'search' | 'menu' | 'table' | 'business';
  portalName?: string;
  searchLabel?: string;
  targetName?: string;
  tableHint?: string;
  auth?: LoginWithFieldsOptions;
  recoveryPath?: ExecutionContextRecoveryStep[];
  timeout?: number;
};

type PageState = {
  loginFormVisible: boolean;
  portalPromptVisible: boolean;
  workbenchSurfaceVisible: boolean;
  authenticatedSurfaceVisible: boolean;
  urlLooksLikeLogin: boolean;
  titleLooksLikeLogin: boolean;
};

type RecoveryReplayResult = {
  activePage: Page;
  replayedStepCount: number;
};

class RecoveryReplayError extends Error {
  constructor(
    readonly activePage: Page,
    readonly step: ExecutionContextRecoveryStep,
    readonly stepIndex: number,
    readonly originalError: unknown,
  ) {
    super(`Recovery step ${stepIndex + 1} (${step.action}) failed: ${errorMessage(originalError)}`);
    this.name = 'RecoveryReplayError';
  }
}

const PORTAL_PROMPT_PATTERN =
  /请选择[^\n]{0,20}(?:门户|工作区|工作台|租户|组织)|选择(?:门户|工作区|工作台|租户|组织)|choose\s+(?:a\s+)?(?:portal|workspace|workbench|tenant|organization)|select\s+(?:a\s+)?(?:portal|workspace|workbench|tenant|organization)/i;
const LOGIN_BUTTON_PATTERN = /^(?:login|sign\s*in|log\s*in|登录|登陆)$/i;
const LOGIN_URL_PATTERN = /(?:^|[/#?=&_-])(?:login|signin|sign-in)(?:$|[/#?=&_.-])/i;
const LOGIN_TITLE_PATTERN = /login|sign\s*in|登录|登陆/i;
const WORKBENCH_SURFACE_SELECTOR = [
  'main',
  'nav',
  'aside',
  '[role="main"]',
  '[role="navigation"]',
  '[role="menu"]',
  '[role="menubar"]',
  '[role="searchbox"]',
  'input[type="search"]',
  'table',
  '.el-table',
  '.el-menu',
  '.ant-table-wrapper',
  '.sidebar',
  '.side-menu',
  '.app-main',
  '.main-content',
].join(', ');
// A generic <main> is also used by the login page, so it is not enough to
// prove that the current page is an authenticated workbench.  These stable
// navigation/data/search surfaces are post-login signals and take precedence
// over stale login controls that some SPA shells leave mounted while loading.
const AUTHENTICATED_SURFACE_SELECTOR = [
  'nav',
  'aside',
  '[role="main"]',
  '[role="navigation"]',
  '[role="menu"]',
  '[role="searchbox"]',
  'input[type="search"]',
  'table',
  '.el-table',
  '.ant-table-wrapper',
  '.app-main',
  '.main-content',
].join(', ');

export async function ensureExecutionContext(
  page: Page,
  options: ExecutionContextGuardOptions,
): Promise<Page> {
  const timeout = options.timeout ?? 30000;
  const deadline = Date.now() + timeout;
  let activePage = latestLivePage(page);
  let recoveredState = false;
  let replayedPath = false;
  let replayedStepCount = 0;
  let recoveryTrigger = '';

  let state = await inspectPageState(activePage);
  if (state.portalPromptVisible) {
    activePage = await selectRequiredPortal(activePage, options, deadline);
    recoveredState = true;
    recoveryTrigger = 'portal-selection';
    state = await waitForKnownStateTransition(activePage, options, deadline, true);
  } else if (state.loginFormVisible) {
    const blocker = await detectVisibleLoginBlocker(activePage);
    if (blocker) {
      return failHumanBlocked(activePage, options, blocker.reason, blocker.message);
    }
    const auth = resolveRuntimeAuth(options.auth);
    const missingChallenge = await missingChallengeBlocker(activePage, auth);
    if (missingChallenge) {
      return failHumanBlocked(activePage, options, missingChallenge.reason, missingChallenge.message);
    }
    if (!canAttemptLogin(auth)) {
      return failExecutionContext(
        activePage,
        options,
        'AUTH_STATE_NOT_READY',
        '当前业务动作遇到登录表单，但没有可用于自动恢复的完整运行凭据。',
        'restore_runtime_credentials_then_replay_failed_action',
      );
    }

    try {
      activePage = await loginWithFields(activePage, auth);
    } catch (error) {
      const blockerAfterLogin = await detectVisibleLoginBlocker(activePage);
      if (blockerAfterLogin) {
        return failHumanBlocked(
          activePage,
          options,
          blockerAfterLogin.reason,
          blockerAfterLogin.message,
        );
      }
      return failExecutionContext(
        activePage,
        options,
        'AUTH_STATE_NOT_READY',
        `已有运行凭据未能恢复认证状态：${errorMessage(error)}`,
        'retry_supported_login_then_replay_failed_action',
      );
    }
    recoveredState = true;
    recoveryTrigger = 'authentication';

    const blockerAfterLogin = await detectVisibleLoginBlocker(activePage);
    if (blockerAfterLogin) {
      return failHumanBlocked(activePage, options, blockerAfterLogin.reason, blockerAfterLogin.message);
    }
    state = await inspectPageState(activePage);
    if (state.portalPromptVisible) {
      activePage = await selectRequiredPortal(activePage, options, deadline);
      state = await waitForKnownStateTransition(activePage, options, deadline, true);
    }
  }

  if (recoveredState && options.recoveryPath?.length) {
    try {
      const replay = await replaySafeNavigation(activePage, options.recoveryPath);
      activePage = replay.activePage;
      replayedStepCount = replay.replayedStepCount;
      replayedPath = replayedStepCount > 0;
    } catch (error) {
      return failRecoveryReplay(activePage, options, error, recoveryTrigger || 'state-recovery');
    }
  }

  let preconditionReady = await actionPreconditionReady(
    activePage,
    options,
    Math.min(1200, remaining(deadline)),
  );
  if (
    !preconditionReady &&
    !replayedPath &&
    options.recoveryPath?.length &&
    !isDeepBusinessRoute(activePage.url()) &&
    (await recoveryPathCanStart(activePage, options.recoveryPath, Math.min(500, remaining(deadline))))
  ) {
    recoveryTrigger = 'observed-recovery-root';
    try {
      const replay = await replaySafeNavigation(activePage, options.recoveryPath);
      activePage = replay.activePage;
      replayedStepCount = replay.replayedStepCount;
      replayedPath = replayedStepCount > 0;
    } catch (error) {
      return failRecoveryReplay(activePage, options, error, recoveryTrigger);
    }
    preconditionReady = await actionPreconditionReady(
      activePage,
      options,
      Math.min(1200, remaining(deadline)),
    );
  }

  if (!preconditionReady) {
    const waitResult = await waitForRequiredActionSurface(
      activePage,
      options,
      deadline,
    );
    state = waitResult.state;
    preconditionReady = waitResult.ready;
  } else {
    state = await inspectPageState(activePage);
  }

  if (state.portalPromptVisible) {
    return failExecutionContext(
      activePage,
      options,
      'PORTAL_SELECTION_REQUIRED',
      '业务动作执行前仍停留在门户、工作区、租户或组织选择界面。',
      'select_intended_portal_then_replay_failed_action',
    );
  }
  if (state.loginFormVisible && !(await actionPreconditionReady(activePage, options, 300))) {
    return failExecutionContext(
      activePage,
      options,
      'AUTH_STATE_NOT_READY',
      '业务动作执行前仍处于登录表单，认证状态尚未恢复。',
      'retry_supported_login_then_replay_failed_action',
    );
  }
  if (!preconditionReady) {
    return failExecutionContext(
      activePage,
      options,
      recoveredState || replayedPath ? 'NAVIGATION_NOT_COMPLETED' : 'PRECONDITION_NOT_MET',
      recoveredState || replayedPath
        ? '已恢复认证或重放安全导航，但目标工作台/业务页面仍未完成加载。'
        : '当前页面未满足该业务动作所需的工作台、菜单、搜索或表格前置状态。',
      recoveredState || replayedPath
        ? 'reexplore_observed_navigation_state_then_replay_failed_action'
        : 'reexplore_active_page_then_replay_failed_action',
      {
        recoveryPathReplayAttempted: replayedPath,
        recoveryTrigger,
        replayedStepCount,
        recoveryPathStartAvailable: options.recoveryPath?.length
          ? await recoveryPathCanStart(activePage, options.recoveryPath, 150)
          : false,
        deepBusinessRoute: isDeepBusinessRoute(activePage.url()),
      },
    );
  }

  if (recoveredState || replayedPath) {
    console.error(
      `AGENT_EXECUTION_CONTEXT_RECOVERED:${JSON.stringify({
        action: options.action,
        portalName: options.portalName || '',
        replayedPath,
        replayedStepCount,
        recoveryTrigger,
        currentUrl: activePage.url(),
      })}`,
    );
  }
  return activePage;
}

async function selectRequiredPortal(
  page: Page,
  options: ExecutionContextGuardOptions,
  deadline: number,
): Promise<Page> {
  const portalName = options.portalName?.trim();
  if (!portalName) {
    return failExecutionContext(
      page,
      options,
      'PORTAL_SELECTION_REQUIRED',
      '检测到门户/工作区选择界面，但 Planner/DSL 未提供唯一目标，不能任意选择候选。',
      'add_planner_target_portal_then_replay_failed_action',
    );
  }
  try {
    return await clickTextAndMaybeSwitchPage(page, portalName, {
      timeout: Math.max(1000, Math.min(10000, remaining(deadline))),
      newPageTimeout: Math.max(500, Math.min(5000, remaining(deadline))),
    });
  } catch (error) {
    return failExecutionContext(
      page,
      options,
      'PORTAL_SELECTION_REQUIRED',
      `无法唯一选择 Planner 指定的门户/工作区“${portalName}”：${errorMessage(error)}`,
      'repair_portal_target_role_scope_then_replay_failed_action',
    );
  }
}

async function replaySafeNavigation(
  page: Page,
  steps: ExecutionContextRecoveryStep[],
): Promise<RecoveryReplayResult> {
  let activePage = page;
  let replayedStepCount = 0;
  for (let stepIndex = 0; stepIndex < steps.length; stepIndex += 1) {
    const step = steps[stepIndex];
    try {
      if (step.action === 'search_and_select') {
        activePage = await searchAndSelectResult(activePage, {
          label: step.label,
          value: step.value,
          resultText: step.resultText,
          timeout: step.timeout,
        });
      } else if (step.action === 'click_menu_item') {
        await clickMenuItem(activePage, step.text);
      } else if (step.action === 'expand_sidebar_group') {
        await expandSidebarGroup(activePage, {
          name: step.text,
          preferredRole: step.preferredRole,
          exact: step.exact,
          scope: step.scope,
          expectedChild: step.expectedChild,
        });
      } else if (step.action === 'click_sidebar_item') {
        await clickSidebarItem(activePage, {
          name: step.text,
          preferredRole: step.preferredRole,
          exact: step.exact,
          scope: step.scope,
          parentName: step.parentName,
          expectedUrlContains: step.expectedUrlContains,
          expectedText: step.expectedText,
        });
      } else {
        activePage = await clickTextAndMaybeSwitchPage(activePage, step.text);
      }
      replayedStepCount += 1;
    } catch (error) {
      throw new RecoveryReplayError(activePage, step, stepIndex, error);
    }
  }
  return { activePage, replayedStepCount };
}

async function recoveryPathCanStart(
  page: Page,
  steps: ExecutionContextRecoveryStep[],
  probeTimeout: number,
): Promise<boolean> {
  const first = steps[0];
  if (!first) return false;
  if (first.action === 'search_and_select') {
    const labelPattern = displayTextContainsPattern(first.label);
    const candidates = [
      page.getByRole('searchbox', { name: labelPattern }),
      page.getByRole('textbox', { name: labelPattern }),
      page.getByLabel(labelPattern),
      page.getByPlaceholder(labelPattern),
    ];
    return anyUniqueVisibleEditable(candidates, probeTimeout);
  }

  const navigationScope = page.locator(
    'aside, nav, [role="navigation"], [role="menu"], .sidebar, .side-menu, .el-menu',
  );
  const text = first.text.trim();
  if (!text) return false;
  const displayExactPattern = displayTextExactPattern(text);
  if (first.action === 'click_menu_item') {
    return anyUniqueVisible([
      navigationScope.getByRole('menuitem', { name: displayExactPattern }),
      navigationScope.getByText(displayExactPattern),
    ]);
  }
  if (first.action === 'expand_sidebar_group') {
    const nameMatcher = (first.exact ?? true) ? displayExactPattern : text;
    return anyUniqueVisible([
      navigationScope.getByRole(first.preferredRole || 'menuitem', { name: nameMatcher, exact: first.exact === false ? false : undefined }),
      navigationScope.getByText(nameMatcher, { exact: first.exact === false ? false : undefined }),
    ]);
  }
  if (first.action === 'click_sidebar_item') {
    const nameMatcher = (first.exact ?? true) ? displayExactPattern : text;
    return anyUniqueVisible([
      navigationScope.getByRole(first.preferredRole || 'menuitem', { name: nameMatcher, exact: first.exact === false ? false : undefined }),
      navigationScope.getByText(nameMatcher, { exact: first.exact === false ? false : undefined }),
    ]);
  }
  return anyUniqueVisible([
    page.getByRole('button', { name: displayExactPattern }),
    page.getByRole('link', { name: displayExactPattern }),
  ]);
}

async function anyUniqueVisibleEditable(candidates: Locator[], probeTimeout: number): Promise<boolean> {
  const deadline = Date.now() + Math.max(50, probeTimeout);
  const candidate = unionLocators(candidates);
  if (!candidate) return false;
  do {
    const count = await candidate.count().catch(() => 0);
    let visibleEditableCount = 0;
    for (let index = 0; index < count; index += 1) {
      const item = candidate.nth(index);
      if (
        (await item.isVisible().catch(() => false)) &&
        (await item.isEditable().catch(() => false))
      ) {
        visibleEditableCount += 1;
      }
    }
    if (visibleEditableCount === 1) return true;
    if (Date.now() < deadline) await delay(50);
  } while (Date.now() < deadline);
  return false;
}

async function anyUniqueVisible(candidates: Locator[]): Promise<boolean> {
  const candidate = unionLocators(candidates);
  if (!candidate) return false;
  const count = await candidate.count().catch(() => 0);
  let visibleCount = 0;
  for (let index = 0; index < count; index += 1) {
    if (await candidate.nth(index).isVisible().catch(() => false)) visibleCount += 1;
  }
  return visibleCount === 1;
}

function unionLocators(candidates: Locator[]): Locator | null {
  return candidates.reduce<Locator | null>(
    (combined, candidate) => (combined ? combined.or(candidate) : candidate),
    null,
  );
}

async function waitForRequiredActionSurface(
  page: Page,
  options: ExecutionContextGuardOptions,
  deadline: number,
): Promise<{ state: PageState; ready: boolean }> {
  let state = await inspectPageState(page);
  while (Date.now() <= deadline) {
    state = await inspectPageState(page);
    if (state.portalPromptVisible || state.loginFormVisible) return { state, ready: false };
    if (await actionPreconditionReady(page, options, Math.min(250, remaining(deadline)))) {
      return { state, ready: true };
    }
    await delay(100);
  }
  return { state, ready: false };
}

async function waitForKnownStateTransition(
  page: Page,
  options: ExecutionContextGuardOptions,
  deadline: number,
  navigationStarted: boolean,
): Promise<PageState> {
  let lastState = await inspectPageState(page);
  while (Date.now() <= deadline) {
    lastState = await inspectPageState(page);
    const actionReady = await actionPreconditionReady(page, options, Math.min(800, remaining(deadline)));
    if (actionReady && (!lastState.portalPromptVisible || !navigationStarted)) {
      return lastState;
    }
    if (
      !lastState.portalPromptVisible &&
      !lastState.loginFormVisible &&
      (lastState.workbenchSurfaceVisible || (!lastState.urlLooksLikeLogin && !lastState.titleLooksLikeLogin))
    ) {
      return lastState;
    }
    await delay(200);
  }
  return lastState;
}

async function actionPreconditionReady(
  page: Page,
  options: ExecutionContextGuardOptions,
  probeTimeout: number,
): Promise<boolean> {
  if (options.action === 'search' && options.searchLabel?.trim()) {
    const label = options.searchLabel.trim();
    return findStableSearchField(
      page,
      displayTextContainsPattern(label),
      label,
      Math.max(100, probeTimeout),
    )
      .then(() => true)
      .catch(() => false);
  }
  if (options.action === 'menu' && options.targetName?.trim()) {
    return anyVisible(page.getByText(displayTextExactPattern(options.targetName.trim())));
  }
  if (options.action === 'table') {
    const tables = page.locator('table, .el-table, .ant-table-wrapper');
    const count = await tables.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      const table = tables.nth(index);
      if (!(await table.isVisible().catch(() => false))) continue;
      // tableHint is a preference used by clickTableRowAction to rank tables.
      // A page/breadcrumb title is not required to be repeated inside table cells.
      return true;
    }
    return false;
  }
  const state = await inspectPageState(page);
  return (
    !state.portalPromptVisible &&
    (!state.loginFormVisible || state.workbenchSurfaceVisible) &&
    (state.workbenchSurfaceVisible || (!state.urlLooksLikeLogin && !state.titleLooksLikeLogin))
  );
}

async function inspectPageState(page: Page): Promise<PageState> {
  const title = await page.title().catch(() => '');
  const loginButtons = page.getByRole('button', { name: LOGIN_BUTTON_PATTERN });
  const passwordFields = page.locator('input[type="password"]');
  const portalPrompts = page.getByText(PORTAL_PROMPT_PATTERN);
  const urlLooksLikeLogin = LOGIN_URL_PATTERN.test(page.url());
  const titleLooksLikeLogin = LOGIN_TITLE_PATTERN.test(title);
  const authenticatedSurfaceVisible = await anyVisible(page.locator(AUTHENTICATED_SURFACE_SELECTOR));
  const loginControlsVisible = (await anyVisible(passwordFields)) && (await anyVisible(loginButtons));
  return {
    // A shell can retain a disabled/loading login button and password field
    // after authentication.  If the URL/title is not a login surface and a
    // stable workbench/navigation/table/search surface is visible, treat the
    // session as authenticated and let the requested menu/table action run.
    loginFormVisible:
      loginControlsVisible &&
      (urlLooksLikeLogin || titleLooksLikeLogin || !authenticatedSurfaceVisible),
    portalPromptVisible: await anyVisible(portalPrompts),
    workbenchSurfaceVisible: await anyVisible(page.locator(WORKBENCH_SURFACE_SELECTOR)),
    authenticatedSurfaceVisible,
    urlLooksLikeLogin,
    titleLooksLikeLogin,
  };
}

function resolveRuntimeAuth(explicit?: LoginWithFieldsOptions): LoginWithFieldsOptions {
  if (explicit && canAttemptLogin(explicit)) return explicit;
  const strategy = (process.env.TEST_AUTH_STRATEGY || '').trim().toLowerCase();
  if (strategy === 'phone_sms') {
    return compactAuth({
      username: process.env.TEST_PHONE,
      smsCode: process.env.TEST_SMS_CODE,
      otp: process.env.TEST_OTP,
      mfaCode: process.env.TEST_MFA_CODE,
    });
  }
  return compactAuth({
    username: process.env.TEST_USERNAME,
    password: process.env.TEST_PASSWORD,
    captcha: process.env.TEST_CAPTCHA,
    otp: process.env.TEST_OTP,
    mfaCode: process.env.TEST_MFA_CODE,
  });
}

function compactAuth(value: LoginWithFieldsOptions): LoginWithFieldsOptions {
  return Object.fromEntries(
    Object.entries(value).filter(([, candidate]) => typeof candidate === 'string' && candidate.trim() !== ''),
  ) as LoginWithFieldsOptions;
}

function canAttemptLogin(auth: LoginWithFieldsOptions): boolean {
  const username = auth.username?.trim() || '';
  return Boolean(
    username &&
      (auth.password?.trim() || auth.smsCode?.trim() || auth.otp?.trim() || auth.mfaCode?.trim()),
  );
}

async function missingChallengeBlocker(
  page: Page,
  auth: LoginWithFieldsOptions,
): Promise<{ reason: LoginBlockedReason; message: string } | null> {
  const challengeChecks: Array<[Locator, string | undefined, string]> = [
    [page.getByLabel(/sms|短信|手机.*验证码/i).or(page.getByPlaceholder(/sms|短信|手机.*验证码/i)), auth.smsCode, '短信验证码'],
    [page.getByLabel(/otp|一次性口令/i).or(page.getByPlaceholder(/otp|一次性口令/i)), auth.otp, 'OTP'],
    [page.getByLabel(/mfa|2fa|二次验证|多因素/i).or(page.getByPlaceholder(/mfa|2fa|二次验证|多因素/i)), auth.mfaCode, 'MFA'],
    [page.getByLabel(/captcha|图形验证码|图片验证码|校验码|^验证码$/i).or(page.getByPlaceholder(/captcha|图形验证码|图片验证码|校验码|^验证码$/i)), auth.captcha, '验证码'],
  ];
  for (const [locator, configured, label] of challengeChecks) {
    if ((await anyVisible(locator)) && !configured?.trim()) {
      return {
        reason: 'CAPTCHA_OR_MFA',
        message: `页面要求${label}，但当前运行上下文没有可自动使用的对应凭据。`,
      };
    }
  }
  return null;
}

async function failHumanBlocked(
  page: Page,
  options: ExecutionContextGuardOptions,
  reason: LoginBlockedReason,
  message: string,
): Promise<never> {
  return failExecutionContext(
    page,
    options,
    'AUTH_STATE_NOT_READY',
    `HUMAN_BLOCKED:${reason} ${message}`,
    'request_human_auth_or_permission_resolution',
    { blockedReason: reason },
  );
}

async function failExecutionContext(
  page: Page,
  options: ExecutionContextGuardOptions,
  failureType: RunnerFailureType,
  message: string,
  recommendedRepair: string,
  extraTarget: Record<string, unknown> = {},
): Promise<never> {
  const title = await page.title().catch(() => '');
  return throwStructuredFailure({
    failure_type: failureType,
    failure_stage: `execution_context_guard:${options.action}`,
    message,
    semantic_target: {
      action: options.action,
      portalName: options.portalName || '',
      searchLabel: options.searchLabel || '',
      targetName: options.targetName || '',
      tableHint: options.tableHint || '',
      ...extraTarget,
    },
    recommended_repair: recommendedRepair,
    current_url: page.url(),
    page_title: title,
  });
}

async function failRecoveryReplay(
  fallbackPage: Page,
  options: ExecutionContextGuardOptions,
  error: unknown,
  recoveryTrigger: string,
): Promise<never> {
  const replayError = error instanceof RecoveryReplayError ? error : null;
  const activePage = replayError?.activePage || fallbackPage;
  const failedStep = replayError?.step;
  const failedStepNumber = replayError ? String(replayError.stepIndex + 1) : '未知';
  return failExecutionContext(
    activePage,
    options,
    'NAVIGATION_NOT_COMPLETED',
    `执行前置状态已恢复，但安全导航重放在第 ${failedStepNumber} 步失败：${errorMessage(
      replayError?.originalError ?? error,
    )}`,
    'reexplore_active_page_repair_recovery_step_then_replay_failed_action',
    {
      recoveryTrigger,
      replayFailedStepIndex: replayError?.stepIndex ?? -1,
      replayFailedStep: failedStep || null,
      replayFailureMessage: errorMessage(replayError?.originalError ?? error),
    },
  );
}

async function anyVisible(locator: Locator): Promise<boolean> {
  const count = await locator.count().catch(() => 0);
  for (let index = 0; index < count; index += 1) {
    if (await locator.nth(index).isVisible().catch(() => false)) return true;
  }
  return false;
}

function latestLivePage(page: Page): Page {
  if (!page.isClosed()) return page;
  return page.context().pages().filter((candidate) => !candidate.isClosed()).at(-1) || page;
}

function remaining(deadline: number): number {
  return Math.max(100, deadline - Date.now());
}

function isDeepBusinessRoute(url: string): boolean {
  const hashRoute = url.match(/#(?<route>\/[^?#]*)/i)?.groups?.route || '';
  if (hashRoute) {
    return hashRoute.split('/').filter(Boolean).length >= 2;
  }
  try {
    return new URL(url).pathname.split('/').filter(Boolean).length >= 2;
  } catch {
    return false;
  }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
