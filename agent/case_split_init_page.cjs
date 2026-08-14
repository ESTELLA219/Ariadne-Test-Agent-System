const LOGIN_BUTTON = /^(login|sign in|log in|登\s*录|登录|登陆)$/i;
const USERNAME = /username|user|account|email|mail|phone|mobile|用户名|用户|账号|帐号|账户|邮箱|手机号/i;
const PASSWORD = /password|passwd|pwd|密码|口令/i;
const CAPTCHA = /captcha|图形验证码|图片验证码|验证码|校验码/i;
const LOGIN_ERROR = /用户名或密码(?:错误|不正确)|密码(?:错误|失效|不正确)|验证码[^。；;\n]{0,30}(?:错误|失效|过期)|invalid\s+(?:username|password|credentials?|captcha)/i;

function scopes(page) {
  return [page, ...page.frames()];
}

async function delay(milliseconds) {
  await new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function firstVisible(candidates, timeout = 30000) {
  const deadline = Date.now() + timeout;
  while (Date.now() <= deadline) {
    for (const locator of candidates) {
      const count = await locator.count().catch(() => 0);
      for (let index = 0; index < count; index += 1) {
        const candidate = locator.nth(index);
        if (await candidate.isVisible().catch(() => false)) return candidate;
      }
    }
    await delay(250);
  }
  return null;
}

function usernameCandidates(page) {
  return scopes(page).flatMap((scope) => [
    scope.getByLabel(USERNAME),
    scope.getByPlaceholder(USERNAME),
    scope.locator('input[type="text"], input:not([type]), input[type="email"], input[type="tel"]'),
  ]);
}

function passwordCandidates(page) {
  return scopes(page).flatMap((scope) => [
    scope.getByLabel(PASSWORD),
    scope.getByPlaceholder(PASSWORD),
    scope.locator('input[type="password"]'),
  ]);
}

function captchaCandidates(page) {
  return scopes(page).flatMap((scope) => [
    scope.getByLabel(CAPTCHA),
    scope.getByPlaceholder(CAPTCHA),
    scope.locator('input[name*="captcha" i], input[name*="code" i]'),
  ]);
}

function loginButtonCandidates(page) {
  return scopes(page).flatMap((scope) => [
    scope.getByRole('button', { name: LOGIN_BUTTON }),
    scope.getByRole('link', { name: LOGIN_BUTTON }),
    scope.getByText(LOGIN_BUTTON),
  ]);
}

async function loginRequired(page) {
  if (/#\/login\b|\/login\b/i.test(page.url())) return true;
  return Boolean(await firstVisible([...passwordCandidates(page), ...loginButtonCandidates(page)], 1200));
}

async function waitForLogin(page, startURL) {
  const deadline = Date.now() + 60000;
  while (Date.now() <= deadline) {
    const bodyText = await page.locator('body').innerText().catch(() => '');
    if (LOGIN_ERROR.test(bodyText)) throw new Error('登录页提示账号、密码或验证码不正确。');
    if (!(await loginRequired(page)) && page.url() !== startURL) return;
    if (/请选择门户|政务门户|工作台|产品入口/.test(bodyText) && !/欢迎使用/.test(bodyText)) return;
    await delay(500);
  }
  throw new Error('登录按钮已提交，但60秒内没有进入登录后的页面。');
}

async function independentCaseSplitLogin(page) {
  if (!(await loginRequired(page))) return;
  const username = process.env.TEST_USERNAME || '';
  const password = process.env.TEST_PASSWORD || '';
  if (!username || !password) throw new Error('所选测试账号缺少用户名或密码。');

  for (let attempt = 0; attempt < 2; attempt += 1) {
    const usernameField = await firstVisible(usernameCandidates(page));
    const passwordField = await firstVisible(passwordCandidates(page));
    const loginButton = await firstVisible(loginButtonCandidates(page));
    if (!usernameField || !passwordField || !loginButton) {
      throw new Error('登录页没有找到可用的账号、密码输入框或登录按钮。');
    }
    await usernameField.fill(username);
    await passwordField.fill(password);
    const captcha = process.env.TEST_CAPTCHA;
    if (captcha) {
      const captchaField = await firstVisible(captchaCandidates(page), 1500);
      if (captchaField) await captchaField.fill(captcha);
    }
    const startURL = page.url();
    await loginButton.click();
    try {
      await waitForLogin(page, startURL);
      return;
    } catch (error) {
      if (attempt > 0 || (error instanceof Error && /不正确/.test(error.message))) throw error;
      await page.reload({ waitUntil: 'domcontentloaded' });
    }
  }
}

exports.default = async ({ page }) => {
  const baseURL = process.env.TEST_BASE_URL?.trim();
  if (!baseURL) throw new Error('用例拆分没有收到测试环境地址。');
  await page.goto(baseURL, { waitUntil: 'domcontentloaded' });
  await independentCaseSplitLogin(page);
  const landingURL = process.env.CASE_SPLIT_LANDING_URL?.trim();
  if (landingURL && page.url() !== landingURL) {
    await page.goto(landingURL, { waitUntil: 'domcontentloaded' });
  }
};
