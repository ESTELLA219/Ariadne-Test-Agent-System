import { expect, test } from '@playwright/test';
import { ensureExecutionContext, searchByLabel, STRUCTURED_FAILURE_PREFIX } from './helpers';

function structuredDiagnostic(error: unknown): Record<string, unknown> {
  const text = String(error instanceof Error ? error.message : error);
  const start = text.indexOf(STRUCTURED_FAILURE_PREFIX);
  expect(start).toBeGreaterThanOrEqual(0);
  return JSON.parse(text.slice(start + STRUCTURED_FAILURE_PREFIX.length));
}

test('selects the explicit portal before probing the workbench search field', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <section id="login-surface">
      <input aria-label="Username" />
      <input aria-label="Password" type="password" />
      <button>Login</button>
    </section>
    <section id="portal-chooser">
      <h2>请选择门户</h2>
      <button id="government">政务门户</button>
      <button>运营门户</button>
    </section>
    <main id="workbench" hidden>
      <label for="business-search">业务搜索</label>
      <input id="business-search" name="query" />
    </main>
    <script>
      document.querySelector('#government').addEventListener('click', () => {
        document.querySelector('#portal-chooser').hidden = true;
        document.querySelector('#workbench').hidden = false;
        location.hash = '/workbench';
      });
    </script>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'search',
    portalName: '政务门户',
    searchLabel: '业务搜索',
    timeout: 4000,
  });

  await expect(activePage).toHaveURL(/#\/workbench$/);
  await expect(activePage.getByLabel('业务搜索')).toBeVisible();
});

test('restores an expired login, selects the portal, replays safe navigation, and retries search', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <section id="login-surface">
      <label>Username <input aria-label="Username" /></label>
      <label>Password <input aria-label="Password" type="password" /></label>
      <button id="login">Login</button>
    </section>
    <section id="portal-chooser" hidden>
      <h2>请选择门户</h2>
      <button id="government">政务门户</button>
      <button>运营门户</button>
    </section>
    <main id="workbench" hidden>
      <button id="orders">订单管理</button>
      <form id="search-form" hidden>
        <label for="business-search">输入关键字进行搜索</label>
        <input id="business-search" name="query" />
        <button type="submit">搜索</button>
      </form>
    </main>
    <script>
      window.loginClicks = 0;
      document.querySelector('#login').addEventListener('click', () => {
        window.loginClicks += 1;
        document.querySelector('#login-surface').hidden = true;
        document.querySelector('#portal-chooser').hidden = false;
      });
      document.querySelector('#government').addEventListener('click', () => {
        document.querySelector('#portal-chooser').hidden = true;
        document.querySelector('#workbench').hidden = false;
        location.hash = '/workbench';
      });
      document.querySelector('#orders').addEventListener('click', () => {
        document.querySelector('#search-form').hidden = false;
        location.hash = '/orders';
      });
      document.querySelector('#search-form').addEventListener('submit', (event) => {
        event.preventDefault();
        event.currentTarget.dataset.submitted = 'yes';
      });
    </script>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'search',
    portalName: '政务门户',
    searchLabel: '输入关键字进行搜索',
    auth: {
      username: 'runtime-user',
      password: 'runtime-password',
    },
    recoveryPath: [{ action: 'click_text', text: '订单管理' }],
    timeout: 6000,
  });

  await searchByLabel(activePage, {
    label: '输入关键字进行搜索',
    value: '乡村文旅',
    timeout: 2000,
  });

  expect(await activePage.evaluate(() => (window as typeof window & { loginClicks: number }).loginClicks)).toBe(1);
  await expect(activePage).toHaveURL(/#\/orders$/);
  await expect(activePage.getByLabel('输入关键字进行搜索')).toHaveValue('乡村文旅');
  await expect(activePage.locator('#search-form')).toHaveAttribute('data-submitted', 'yes');
});

test('does not reauthenticate when the workbench search surface is already ready', async ({ page }) => {
  await page.setContent(`
    <main>
      <form id="search-form">
        <label for="business-search">Catalog keyword</label>
        <input id="business-search" name="query" />
        <button type="submit">Search</button>
      </form>
    </main>
    <script>
      document.querySelector('#search-form').addEventListener('submit', (event) => {
        event.preventDefault();
        event.currentTarget.dataset.submitted = 'yes';
      });
    </script>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'search',
    searchLabel: 'Catalog keyword',
    timeout: 2000,
  });
  await searchByLabel(activePage, {
    label: 'Catalog keyword',
    value: 'camera',
    timeout: 1500,
  });

  await expect(activePage.getByLabel('Catalog keyword')).toHaveValue('camera');
  await expect(activePage.locator('#search-form')).toHaveAttribute('data-submitted', 'yes');
});

test('treats a stable authenticated navigation surface as ready despite stale loading login controls', async ({ page }) => {
  await page.goto('about:blank#/home/index');
  await page.setContent(`
    <section id="stale-login">
      <input aria-label="Password" type="password" />
      <button disabled class="is-loading">登录</button>
    </section>
    <nav aria-label="主菜单">
      <button>投诉建议</button>
    </nav>
    <main><h1>数字乡村平台 - 首页</h1></main>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'menu',
    targetName: '投诉建议',
    auth: {
      username: 'should-not-be-used',
      password: 'should-not-be-used',
    },
    timeout: 2000,
  });

  await expect(activePage.getByText('投诉建议', { exact: true })).toBeVisible();
});

test('does not replay a workbench search from an already-open deep table page', async ({ page }) => {
  await page.goto('about:blank#/ticket-system/order/unified-order');
  await page.setContent(`
    <main>
      <h1>统一订单</h1>
      <table>
        <thead><tr><th>序号</th><th>订单号</th><th>操作</th></tr></thead>
        <tbody><tr><td>6</td><td>ORDER-006</td><td><button>详情</button></td></tr></tbody>
      </table>
    </main>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'table',
    tableHint: '统一订单',
    recoveryPath: [
      {
        action: 'search_and_select',
        label: '输入关键字进行搜索',
        value: '目标应用',
        resultText: '目标应用',
      },
    ],
    timeout: 1000,
  });

  expect(activePage).toBe(page);
  await expect(activePage).toHaveURL(/#\/ticket-system\/order\/unified-order$/);
  await expect(activePage.getByRole('columnheader', { name: '序号' })).toBeVisible();
});

test('replays a safe path only when its first step is visible on the current recovery root', async ({ page }) => {
  await page.goto('about:blank#/workbench');
  await page.setContent(`
    <main id="workbench">
      <label for="app-search">工作台搜索</label>
      <input id="app-search" />
      <button id="app-result">订单应用</button>
    </main>
    <section id="orders" hidden>
      <table><thead><tr><th>序号</th></tr></thead><tbody><tr><td>1</td></tr></tbody></table>
    </section>
    <script>
      document.querySelector('#app-result').addEventListener('click', () => {
        document.querySelector('#workbench').hidden = true;
        document.querySelector('#orders').hidden = false;
        location.hash = '/orders';
      });
    </script>
  `);

  const activePage = await ensureExecutionContext(page, {
    action: 'table',
    tableHint: '订单列表',
    recoveryPath: [
      {
        action: 'search_and_select',
        label: '工作台搜索',
        value: '订单应用',
        resultText: '订单应用',
        timeout: 3000,
      },
    ],
    timeout: 5000,
  });

  await expect(activePage).toHaveURL(/#\/orders$/);
  await expect(activePage.getByRole('columnheader', { name: '序号' })).toBeVisible();
});

test('reports a deep-page precondition miss without replaying an unavailable root path', async ({ page }) => {
  await page.goto('about:blank#/business/orders/detail');
  await page.setContent('<main><h1>订单详情</h1></main>');

  let error: unknown;
  try {
    await ensureExecutionContext(page, {
      action: 'menu',
      targetName: '订单列表',
      recoveryPath: [
        {
          action: 'search_and_select',
          label: '工作台搜索',
          value: '订单应用',
          resultText: '订单应用',
        },
      ],
      timeout: 500,
    });
  } catch (caught) {
    error = caught;
  }

  const diagnostic = structuredDiagnostic(error);
  expect(diagnostic).toMatchObject({
    failure_type: 'PRECONDITION_NOT_MET',
    failure_stage: 'execution_context_guard:menu',
    current_url: 'about:blank#/business/orders/detail',
    semantic_target: {
      action: 'menu',
      targetName: '订单列表',
      recoveryPathReplayAttempted: false,
      recoveryPathStartAvailable: false,
      deepBusinessRoute: true,
    },
  });
});

test('wraps a failed recovery step as active-page navigation diagnostics', async ({ page }) => {
  await page.goto('about:blank#/workbench');
  await page.setContent(`
    <main>
      <label for="app-search">工作台搜索</label>
      <input id="app-search" />
    </main>
  `);

  let error: unknown;
  try {
    await ensureExecutionContext(page, {
      action: 'menu',
      targetName: '业务菜单',
      recoveryPath: [
        {
          action: 'search_and_select',
          label: '工作台搜索',
          value: '不存在的应用',
          resultText: '不存在的应用',
          timeout: 500,
        },
      ],
      timeout: 1500,
    });
  } catch (caught) {
    error = caught;
  }

  const diagnostic = structuredDiagnostic(error);
  expect(diagnostic).toMatchObject({
    failure_type: 'NAVIGATION_NOT_COMPLETED',
    failure_stage: 'execution_context_guard:menu',
    current_url: 'about:blank#/workbench',
    semantic_target: {
      action: 'menu',
      targetName: '业务菜单',
      recoveryTrigger: 'observed-recovery-root',
      replayFailedStepIndex: 0,
      replayFailedStep: {
        action: 'search_and_select',
        label: '工作台搜索',
        value: '不存在的应用',
        resultText: '不存在的应用',
      },
    },
  });
});

test('does not start recovery when the root search control is ambiguous', async ({ page }) => {
  await page.goto('about:blank#/workbench');
  await page.setContent(`
    <main>
      <label>工作台搜索 <input data-search="one" /></label>
      <label>工作台搜索 <input data-search="two" /></label>
    </main>
  `);

  let error: unknown;
  try {
    await ensureExecutionContext(page, {
      action: 'table',
      recoveryPath: [
        {
          action: 'search_and_select',
          label: '工作台搜索',
          value: '订单应用',
          resultText: '订单应用',
        },
      ],
      timeout: 500,
    });
  } catch (caught) {
    error = caught;
  }

  const diagnostic = structuredDiagnostic(error);
  expect(diagnostic).toMatchObject({
    failure_type: 'PRECONDITION_NOT_MET',
    failure_stage: 'execution_context_guard:table',
    semantic_target: {
      recoveryPathReplayAttempted: false,
      recoveryPathStartAvailable: false,
    },
  });
  await expect(page.locator('[data-search="one"]')).toHaveValue('');
  await expect(page.locator('[data-search="two"]')).toHaveValue('');
});

test('returns HUMAN_BLOCKED only for explicit invalid credentials', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <p>用户名或密码错误</p>
    <input aria-label="Username" />
    <input aria-label="Password" type="password" />
    <button>Login</button>
  `);

  await expect(
    ensureExecutionContext(page, {
      action: 'menu',
      targetName: '订单管理',
      auth: { username: 'bad-user', password: 'bad-password' },
      timeout: 1000,
    }),
  ).rejects.toThrow(/HUMAN_BLOCKED:CREDENTIALS_INVALID/);
});

test('returns HUMAN_BLOCKED when an MFA challenge has no runtime value', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <input aria-label="Username" />
    <input aria-label="Password" type="password" />
    <input aria-label="MFA code" />
    <button>Login</button>
  `);

  await expect(
    ensureExecutionContext(page, {
      action: 'table',
      auth: { username: 'runtime-user', password: 'runtime-password' },
      timeout: 1000,
    }),
  ).rejects.toThrow(/HUMAN_BLOCKED:CAPTCHA_OR_MFA/);
});
