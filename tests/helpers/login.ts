import { expect, type Frame, type Locator, type Page } from '@playwright/test';
import { escapeRegExp } from './locator';

export type LoginWithFieldsOptions = {
  username?: string;
  password?: string;
  captcha?: string;
  smsCode?: string;
  otp?: string;
  mfaCode?: string;
};

export type LoginBlockedReason =
  | 'CREDENTIALS_INVALID'
  | 'ACCOUNT_LOCKED'
  | 'CAPTCHA_OR_MFA'
  | 'PERMISSION_DENIED';

const LOGIN_TEXT_PATTERN = /^(login|sign in|log in|\u767b\s*\u5f55|\u767b\u5f55|\u767b\u9646)$/i;
const SMS_LOGIN_MODE_PATTERN =
  /mobile\s*login|sms\s*login|phone\s*login|\u624b\u673a\u53f7\u767b\u5f55|\u624b\u673a\u767b\u5f55|\u9a8c\u8bc1\u7801\u767b\u5f55|\u77ed\u4fe1\u767b\u5f55/i;
const PASSWORD_LOGIN_MODE_PATTERN =
  /account\s*login|password\s*login|username\s*login|\u8d26\u53f7\u5bc6\u7801\u767b\u5f55|\u8d26\u53f7\u767b\u5f55|\u5e10\u53f7\u767b\u5f55|\u7528\u6237\u540d\u767b\u5f55|\u5bc6\u7801\u767b\u5f55/i;
const SEND_CODE_PATTERN =
  /send\s*(sms\s*)?(verification\s*)?code|\u53d1\u9001\u9a8c\u8bc1\u7801|\u83b7\u53d6\u9a8c\u8bc1\u7801|\u91cd\u65b0\u53d1\u9001/i;
const USERNAME_PATTERN =
  /username|user|account|email|mail|phone|mobile|\u7528\u6237\u540d|\u7528\u6237|\u8d26\u53f7|\u5e10\u53f7|\u8d26\u6237|\u90ae\u7bb1|\u624b\u673a\u53f7/i;
const PASSWORD_PATTERN = /password|passwd|pwd|\u5bc6\u7801/i;
const CAPTCHA_PATTERN = /captcha|\u56fe\u5f62\u9a8c\u8bc1\u7801|\u56fe\u7247\u9a8c\u8bc1\u7801|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801/i;
const SMS_CODE_PATTERN =
  /sms|text\s*message|mobile.*code|phone.*code|\u77ed\u4fe1|\u624b\u673a.*(\u7801|\u9a8c\u8bc1)|\u52a8\u6001\u7801|\u9a8c\u8bc1\u7801/i;
const OTP_PATTERN = /otp|one[-\s]?time|\u52a8\u6001\u53e3\u4ee4|\u4e00\u6b21\u6027\u53e3\u4ee4/i;
const MFA_CODE_PATTERN = /mfa|2fa|two[-\s]?factor|\u4e8c\u6b21\u9a8c\u8bc1|\u591a\u56e0\u7d20|\u5b89\u5168\u7801/i;
const RETRYABLE_LOGIN_TEXT_PATTERN =
  /\u64cd\u4f5c\u8d85\u65f6|\u5237\u65b0\u9875\u9762\u91cd\u8bd5|operation\s+timed?\s*out|refresh.*retry/i;
const EMAIL_PATTERN = /^([^@\s]+)@([^@\s]+\.[^@\s]+)$/i;
const AUTHENTICATED_TEXT_PATTERN =
  /logout|log\s*out|sign\s*out|dashboard|workspace|workbench|console|profile|my\s+account|inbox|compose|\u9000\u51fa|\u6ce8\u9500|\u767b\u51fa|\u4e2a\u4eba\u4e2d\u5fc3|\u5de5\u4f5c\u53f0|\u63a7\u5236\u53f0|\u5199\s*\u4fe1|\u6536\s*\u4fe1|\u6536\u4ef6\u7bb1|\u8349\u7a3f\u7bb1|\u5df2\u53d1\u9001/i;
const AUTHENTICATED_URL_PATTERN =
  /(?:^|\/)(?:main|dashboard|home|portal|console|workspace|workbench|inbox|compose)(?:[/?#.]|$)|[?#&]module=|#\/?(?:dashboard|home|portal|console|workspace|workbench|inbox|compose)(?:[/?#]|$)/i;
const AUTHENTICATED_TITLE_PATTERN =
  /dashboard|workspace|workbench|console|\u5de5\u4f5c\u53f0|\u63a7\u5236\u53f0|\u7ba1\u7406\u540e\u53f0/i;
const POST_LOGIN_CHOOSER_PROMPT_PATTERN =
  /(?:\u8bf7\u9009\u62e9|\u9009\u62e9|\u5207\u6362)(?:\u4e00\u4e2a|\u76ee\u6807|\u60a8\u7684|\u4f60\u7684)?\s*(?:\u95e8\u6237|\u5de5\u4f5c\u533a|\u5de5\u4f5c\u53f0|\u79df\u6237|\u7ec4\u7ec7|\u9879\u76ee|\u5e94\u7528|\u73af\u5883|\u56e2\u961f)|(?:choose|select|switch\s+to)\s+(?:an?\s+|the\s+|your\s+)?(?:portal|workspace|workbench|tenant|organization|project|application|environment|team)\b/i;

class RetryableLoginError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'RetryableLoginError';
  }
}

export async function loginWithFields(page: Page, options: LoginWithFieldsOptions): Promise<Page> {
  const rawUsername = options.username ?? '';
  const passwordProvided = Object.prototype.hasOwnProperty.call(options, 'password');
  const password = options.password ?? '';
  const smsCode = options.smsCode ?? process.env.TEST_SMS_CODE;
  const otp = options.otp ?? process.env.TEST_OTP;
  const mfaCode = options.mfaCode ?? process.env.TEST_MFA_CODE;
  const smsCodeProvided = hasLoginValue(smsCode);
  const securityOnlyLogin = !passwordProvided && (smsCodeProvided || hasLoginValue(otp) || hasLoginValue(mfaCode));
  const captcha = options.captcha ?? (securityOnlyLogin ? undefined : process.env.TEST_CAPTCHA);

  let lastError: unknown;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const existingPostLoginPage = await waitForExistingPostLoginPage(page, attempt === 0 ? 3000 : 1000);
    if (existingPostLoginPage) {
      return existingPostLoginPage;
    }

    if (attempt < 2 && (await isBlankInitialAppShell(page))) {
      page = await reloadLoginPageForRetry(page);
      continue;
    }

    if (securityOnlyLogin) {
      await clickOptionalLoginMode(page, SMS_LOGIN_MODE_PATTERN);
    } else if (passwordProvided) {
      await clickOptionalLoginMode(page, PASSWORD_LOGIN_MODE_PATTERN);
    }

    const username = await usernameForVisibleLoginForm(page, rawUsername);

    await fillField(() => usernameFieldCandidates(page), username, 'username/account field');
    if (!securityOnlyLogin || passwordProvided) {
      await fillField(() => passwordFieldCandidates(page), password, 'password field');
    }

    await fillOptionalField(() => captchaFieldCandidates(page), captcha, 'captcha/security code field');
    if (smsCodeProvided) {
      await clickOptionalSendCode(page);
    }
    await fillOptionalField(() => smsCodeFieldCandidates(page), smsCode, 'SMS/mobile verification code field');
    await fillOptionalField(() => otpFieldCandidates(page), otp, 'OTP field');
    await fillOptionalField(() => mfaCodeFieldCandidates(page), mfaCode, 'MFA code field');

    const loginButton = await firstVisibleDynamic(() => loginButtonCandidates(page), 'login button', { timeout: 30000 });
    await expect(loginButton).toBeEnabled({ timeout: 30000 });
    const beforeSubmitUrl = page.url();
    await loginButton.click({ timeout: 30000 });

    try {
      return await waitForLoginTransition(page, beforeSubmitUrl);
    } catch (error) {
      lastError = error;
      if (error instanceof RetryableLoginError && attempt === 0) {
        page = await reloadLoginPageForRetry(page);
        continue;
      }
      throw error;
    }
  }

  if (lastError instanceof Error) {
    throw lastError;
  }
  throw new Error('Login did not complete.');
}
function hasLoginValue(value: string | undefined): boolean {
  return value !== undefined && value.trim() !== '';
}

async function fillField(candidates: () => Locator[], value: string, description: string): Promise<void> {
  const field = await firstVisibleDynamic(candidates, description);
  await expect(field).toBeEditable();
  await field.fill(value);
}

async function fillOptionalField(
  candidates: () => Locator[],
  value: string | undefined,
  description: string,
): Promise<void> {
  if (value === undefined || value === '') {
    return;
  }
  const field = await optionalFirstVisible(candidates);
  if (!field) {
    return;
  }
  await expect(field, description).toBeEditable();
  await field.fill(value);
}

async function firstVisibleDynamic(
  candidates: () => Locator[],
  description: string,
  options: { timeout?: number; interval?: number } = {},
): Promise<Locator> {
  const timeout = options.timeout ?? 30000;
  const interval = options.interval ?? 250;
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const candidate = await firstVisibleOnce(candidates());
    if (candidate) {
      return candidate;
    }
    await delay(interval);
  }

  throw new Error(`Could not find visible element within ${timeout}ms: ${description}`);
}

async function optionalFirstVisible(candidates: () => Locator[]): Promise<Locator | null> {
  return firstVisibleOnce(candidates());
}

async function clickOptionalLoginMode(page: Page, pattern: RegExp): Promise<void> {
  const toggle = await optionalFirstVisible(() => loginModeCandidates(page, pattern));
  if (!toggle) {
    return;
  }
  if (await toggle.isEnabled().catch(() => true)) {
    await toggle.click({ timeout: 5000 }).catch(() => undefined);
    await page.waitForTimeout(300).catch(() => undefined);
  }
}

async function clickOptionalSendCode(page: Page): Promise<void> {
  const sendButton = await optionalFirstVisible(() => sendCodeCandidates(page));
  if (!sendButton) {
    return;
  }
  if (await sendButton.isEnabled().catch(() => false)) {
    await sendButton.click({ timeout: 10000 }).catch(() => undefined);
    await page.waitForTimeout(500).catch(() => undefined);
  }
}

async function firstVisibleOnce(candidates: Locator[]): Promise<Locator | null> {
  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      const candidate = locator.nth(index);
      if (await candidate.isVisible().catch(() => false)) {
        return candidate;
      }
    }
  }
  return null;
}

async function waitForLoginTransition(page: Page, startUrl: string, timeout = 60000): Promise<Page> {
  const context = page.context();
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const candidates = context.pages().filter((candidate) => !candidate.isClosed()).reverse();
    for (const candidate of candidates) {
      if (await hasPostLoginState(candidate, startUrl)) {
        return candidate;
      }
    }

    for (const candidate of candidates) {
      const blocker = await detectVisibleLoginBlocker(candidate);
      if (blocker) {
        throw new Error(`HUMAN_BLOCKED:${blocker.reason} ${blocker.message}`);
      }
    }

    for (const candidate of candidates) {
      if (await anyVisible(retryableLoginErrorCandidates(candidate))) {
        throw new RetryableLoginError('Login hit a retryable timeout state; refreshing the login page and trying once more.');
      }
    }

    let loginSurfaceVisible = false;
    for (const candidate of candidates) {
      const passwordVisible = await anyVisible(passwordFieldCandidates(candidate));
      const loginVisible = await anyVisible(loginButtonCandidates(candidate));
      if (passwordVisible || loginVisible) {
        loginSurfaceVisible = true;
        break;
      }
    }
    if (!loginSurfaceVisible && candidates.length > 0) {
      const candidate = candidates[0];
      if (candidate.url() !== startUrl) {
        return candidate;
      }
    }
    if (candidates.length === 0) {
      throw new Error('Login closed every browser page before a post-login page appeared.');
    }
    await delay(500);
  }

  throw new Error(`Login did not reach a post-login state within ${timeout}ms.`);
}

async function waitForExistingPostLoginPage(page: Page, timeout: number): Promise<Page | null> {
  const context = page.context();
  const startUrl = page.isClosed() ? '' : page.url();
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    const candidates = context.pages().filter((candidate) => !candidate.isClosed()).reverse();
    for (const candidate of candidates) {
      if (await hasPostLoginState(candidate, startUrl)) {
        return candidate;
      }
    }
    await delay(250);
  }
  return null;
}

async function isBlankInitialAppShell(page: Page): Promise<boolean> {
  if (!/#\/?$/.test(page.url())) {
    return false;
  }
  const bodyText = (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').trim();
  if (bodyText) {
    return false;
  }
  return !(
    (await anyVisible(usernameFieldCandidates(page)))
    || (await anyVisible(passwordFieldCandidates(page)))
    || (await anyVisible(loginButtonCandidates(page)))
  );
}

async function reloadLoginPageForRetry(page: Page): Promise<Page> {
  const context = page.context();
  await page.reload({ waitUntil: 'domcontentloaded' }).catch(() => undefined);
  const retryPage = page.isClosed()
    ? context.pages().filter((candidate) => !candidate.isClosed()).at(-1)
    : page;
  if (!retryPage) {
    throw new Error('Login retry could not find an active browser page.');
  }
  await retryPage.waitForLoadState('networkidle', { timeout: 10000 }).catch(() => undefined);
  return retryPage;
}

async function usernameForVisibleLoginForm(page: Page, username: string): Promise<string> {
  const trimmed = username.trim();
  const emailMatch = EMAIL_PATTERN.exec(trimmed);
  if (!emailMatch) {
    return username;
  }

  const [, localPart, domain] = emailMatch;
  if (await anyVisible(fixedEmailDomainCandidates(page, domain))) {
    return localPart;
  }

  return username;
}

function isPostLoginUrl(url: string, startUrl = ''): boolean {
  if (!AUTHENTICATED_URL_PATTERN.test(url)) {
    return false;
  }
  return normalizeUrlForComparison(url) !== normalizeUrlForComparison(startUrl) || /[?#&]module=|#\//i.test(url);
}

async function hasPostLoginState(page: Page, startUrl = ''): Promise<boolean> {
  if (isPostLoginUrl(page.url(), startUrl) || (await hasExplicitPostLoginChooser(page))) {
    return true;
  }

  const loginSurfaceVisible =
    (await anyVisible(passwordFieldCandidates(page))) || (await anyVisible(loginButtonCandidates(page)));
  if (loginSurfaceVisible) {
    return false;
  }

  return (await hasPostLoginTitle(page)) || (await anyVisible(postLoginCandidates(page)));
}

async function hasPostLoginTitle(page: Page): Promise<boolean> {
  const title = await page.title().catch(() => '');
  return AUTHENTICATED_TITLE_PATTERN.test(title);
}

export async function detectVisibleLoginBlocker(
  page: Page,
): Promise<{ reason: LoginBlockedReason; message: string } | null> {
  const text = (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').trim();
  const blockers: Array<[RegExp, LoginBlockedReason, string]> = [
    [
      /用户名或密码(?:错误|不正确)|密码(?:错误|失效|不正确)|invalid\s+(?:username\s+or\s+password|password|credentials?)/i,
      'CREDENTIALS_INVALID',
      '登录页面明确报告用户名或密码无效。',
    ],
    [
      /(?:账号|账户)[^。；;\n]{0,40}(?:锁定|停用|禁用)|account[^.\n]{0,40}(?:locked|disabled|suspended)/i,
      'ACCOUNT_LOCKED',
      '登录页面明确报告账号已锁定、停用或禁用。',
    ],
    [
      /验证码[^。；;\n]{0,30}(?:错误|失效|过期)|captcha[^.\n]{0,40}(?:invalid|required|expired)|(?:mfa|otp|2fa)[^.\n]{0,40}(?:required|needed)|(?:需要|必须|请完成)[^。；;\n]{0,30}(?:短信验证码|二次验证|多因素认证)/i,
      'CAPTCHA_OR_MFA',
      '登录页面明确要求无法自动完成的验证码、OTP 或多因素认证。',
    ],
    [
      /权限不足|无权限|禁止访问|permission\s+denied|access\s+denied|forbidden|\b403\b/i,
      'PERMISSION_DENIED',
      '登录或跳转页面明确报告当前账号权限不足。',
    ],
  ];
  for (const [pattern, reason, message] of blockers) {
    if (pattern.test(text)) return { reason, message };
  }
  return null;
}

function normalizeUrlForComparison(url: string): string {
  return url.replace(/[#?].*$/, '').replace(/\/+$/, '').toLowerCase();
}

async function anyVisible(candidates: Locator[]): Promise<boolean> {
  for (const locator of candidates) {
    const count = await locator.count().catch(() => 0);
    for (let index = 0; index < count; index += 1) {
      if (await locator.nth(index).isVisible().catch(() => false)) {
        return true;
      }
    }
  }
  return false;
}

function loginScopes(page: Page): Array<Page | Frame> {
  return [page, ...page.frames()];
}

function usernameFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(USERNAME_PATTERN),
    scope.getByPlaceholder(USERNAME_PATTERN),
    scope.locator('input[type="text"], input:not([type]), input[type="email"], input[type="tel"]'),
  ]);
}

function passwordFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(PASSWORD_PATTERN),
    scope.getByPlaceholder(PASSWORD_PATTERN),
    scope.locator('input[type="password"]'),
  ]);
}

function loginButtonCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByRole('button', { name: LOGIN_TEXT_PATTERN }),
    scope.getByRole('link', { name: LOGIN_TEXT_PATTERN }),
    scope.getByText(LOGIN_TEXT_PATTERN),
  ]);
}

function loginModeCandidates(page: Page, pattern: RegExp): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByRole('tab', { name: pattern }),
    scope.getByRole('button', { name: pattern }),
    scope.getByRole('link', { name: pattern }),
    scope.getByText(pattern),
  ]);
}

function sendCodeCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByRole('button', { name: SEND_CODE_PATTERN }),
    scope.getByRole('link', { name: SEND_CODE_PATTERN }),
    scope.getByText(SEND_CODE_PATTERN),
  ]);
}

function postLoginCandidates(page: Page): Locator[] {
  return [
    ...loginScopes(page).flatMap((scope) => [
      scope.getByText(AUTHENTICATED_TEXT_PATTERN),
      scope.getByRole('link', { name: AUTHENTICATED_TEXT_PATTERN }),
      scope.getByRole('button', { name: AUTHENTICATED_TEXT_PATTERN }),
    ]),
  ];
}

async function hasExplicitPostLoginChooser(page: Page): Promise<boolean> {
  const prompts = page.getByText(POST_LOGIN_CHOOSER_PROMPT_PATTERN);
  const promptCount = await prompts.count().catch(() => 0);
  for (let promptIndex = 0; promptIndex < promptCount; promptIndex += 1) {
    const prompt = prompts.nth(promptIndex);
    if (!(await prompt.isVisible().catch(() => false))) {
      continue;
    }

    const boundaries = [
      prompt.locator(
        'xpath=ancestor::*[@role="dialog" or @role="listbox" or @role="radiogroup" or @role="group" or self::section or self::main or self::form][1]',
      ),
      prompt.locator('xpath=..'),
      prompt.locator('xpath=../..'),
    ];
    for (const boundary of boundaries) {
      if ((await boundary.count().catch(() => 0)) === 0 || !(await boundary.first().isVisible().catch(() => false))) {
        continue;
      }
      const controls = boundary
        .first()
        .locator('button, a, [role="button"], [role="link"], [role="option"], [role="radio"], [role="menuitem"], [role="tab"]');
      const controlCount = await controls.count().catch(() => 0);
      for (let controlIndex = 0; controlIndex < controlCount; controlIndex += 1) {
        const control = controls.nth(controlIndex);
        if (!(await control.isVisible().catch(() => false))) {
          continue;
        }
        const label = (await control.innerText().catch(() => '')).replace(/\s+/g, ' ').trim();
        if (
          label
          && !LOGIN_TEXT_PATTERN.test(label)
          && !POST_LOGIN_CHOOSER_PROMPT_PATTERN.test(label)
        ) {
          return true;
        }
      }

      // Some SPAs expose chooser cards as plain div/span containers and rely
      // only on a click handler or `cursor: pointer`.  The explicit chooser
      // prompt is still required, so this is not a page-keyword shortcut.  A
      // compact, visible, enabled descendant with real DOM click semantics is
      // sufficient evidence that the prompt has at least one actionable
      // choice even when the application omitted an ARIA role.
      const genericCandidates = boundary.first().locator('*');
      const genericCount = Math.min(await genericCandidates.count().catch(() => 0), 160);
      for (let candidateIndex = 0; candidateIndex < genericCount; candidateIndex += 1) {
        const candidate = genericCandidates.nth(candidateIndex);
        if (!(await candidate.isVisible().catch(() => false))) {
          continue;
        }
        const label = (await candidate.innerText().catch(() => '')).replace(/\s+/g, ' ').trim();
        if (
          !label
          || label.length > 80
          || LOGIN_TEXT_PATTERN.test(label)
          || POST_LOGIN_CHOOSER_PROMPT_PATTERN.test(label)
        ) {
          continue;
        }
        const actionable = await candidate
          .evaluate((element) => {
            const target = element as HTMLElement;
            const role = (target.getAttribute('role') || '').toLowerCase();
            const semanticRole = ['button', 'link', 'option', 'radio', 'menuitem', 'tab'].includes(role);
            const tag = target.tagName.toLowerCase();
            const nativeControl = tag === 'button' || (tag === 'a' && target.hasAttribute('href'));
            const explicitHandler = typeof target.onclick === 'function' || target.hasAttribute('onclick');
            const keyboardTarget = target.tabIndex >= 0;
            const pointerTarget = window.getComputedStyle(target).cursor === 'pointer';
            return !target.hasAttribute('disabled')
              && target.getAttribute('aria-disabled') !== 'true'
              && (semanticRole || nativeControl || explicitHandler || keyboardTarget || pointerTarget);
          })
          .catch(() => false);
        if (actionable) {
          return true;
        }
      }
    }
  }
  return false;
}

function captchaFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(CAPTCHA_PATTERN),
    scope.getByPlaceholder(CAPTCHA_PATTERN),
    scope.locator(`input[name*="${escapeRegExp('captcha')}" i], input[name*="${escapeRegExp('code')}" i]`),
  ]);
}

function smsCodeFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(SMS_CODE_PATTERN),
    scope.getByPlaceholder(SMS_CODE_PATTERN),
    scope.locator(
      `input[name*="${escapeRegExp('sms')}" i], input[name*="${escapeRegExp('mobileCode')}" i], input[name*="${escapeRegExp('phoneCode')}" i]`,
    ),
  ]);
}

function otpFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(OTP_PATTERN),
    scope.getByPlaceholder(OTP_PATTERN),
    scope.locator(`input[name*="${escapeRegExp('otp')}" i]`),
  ]);
}

function mfaCodeFieldCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [
    scope.getByLabel(MFA_CODE_PATTERN),
    scope.getByPlaceholder(MFA_CODE_PATTERN),
    scope.locator(`input[name*="${escapeRegExp('mfa')}" i], input[name*="${escapeRegExp('2fa')}" i]`),
  ]);
}

function fixedEmailDomainCandidates(page: Page, domain: string): Locator[] {
  const domainPattern = new RegExp(`@${escapeRegExp(domain)}\\b`, 'i');
  return loginScopes(page).flatMap((scope) => [scope.getByText(domainPattern)]);
}

function retryableLoginErrorCandidates(page: Page): Locator[] {
  return loginScopes(page).flatMap((scope) => [scope.getByText(RETRYABLE_LOGIN_TEXT_PATTERN)]);
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
