import { test, expect } from '@playwright/test';
import { loginWithFields } from './helpers/login';

test('login helper accepts an unseen environment chooser while login DOM remains mounted', async ({ page }) => {
  await page.setContent(`
    <input aria-label="Username" value="already submitted" />
    <input aria-label="Password" type="password" value="already submitted" />
    <button id="login">Login</button>
    <section role="dialog">
      <h2>Select environment</h2>
      <button>Northstar Sandbox</button>
    </section>
    <script>
      window.loginClicks = 0;
      document.querySelector('#login').addEventListener('click', () => window.loginClicks += 1);
    </script>
  `);

  const activePage = await loginWithFields(page, {
    username: 'must-not-be-filled',
    password: 'must-not-be-filled',
  });

  await expect(activePage.getByText('Select environment')).toBeVisible();
  await expect(activePage.getByLabel('Username')).toHaveValue('already submitted');
  await expect(activePage.getByLabel('Password')).toHaveValue('already submitted');
  expect(await activePage.evaluate(() => (window as typeof window & { loginClicks: number }).loginClicks)).toBe(0);
});

test('login helper accepts chooser cards implemented as generic pointer containers', async ({ page }) => {
  await page.setContent(`
    <input aria-label="Username" value="already submitted" />
    <input aria-label="Password" type="password" value="already submitted" />
    <button id="login">Login</button>
    <section>
      <h2>Select workspace</h2>
      <div class="choice-card" style="cursor: pointer">Orchid Test Space</div>
      <div class="choice-card" style="cursor: pointer">Cobalt Test Space</div>
    </section>
    <script>
      window.loginClicks = 0;
      document.querySelector('#login').addEventListener('click', () => window.loginClicks += 1);
    </script>
  `);

  const activePage = await loginWithFields(page, {
    username: 'must-not-be-filled',
    password: 'must-not-be-filled',
  });

  await expect(activePage.getByText('Select workspace')).toBeVisible();
  await expect(activePage.getByText('Orchid Test Space')).toBeVisible();
  await expect(activePage.getByLabel('Username')).toHaveValue('already submitted');
  expect(await activePage.evaluate(() => (window as typeof window & { loginClicks: number }).loginClicks)).toBe(0);
});

test('login helper requires a visible choice control and does not accept a chooser-like prompt alone', async ({ page }) => {
  await page.setContent(`
    <section id="login-surface">
      <input aria-label="Username" />
      <input aria-label="Password" type="password" />
      <button id="login">Login</button>
      <p>Select environment</p>
    </section>
    <script>
      window.loginClicks = 0;
      document.querySelector('#login').addEventListener('click', () => {
        window.loginClicks += 1;
        document.querySelector('#login-surface').hidden = true;
        window.history.replaceState({}, '', '#/ready');
      });
    </script>
  `);

  const activePage = await loginWithFields(page, {
    username: 'tester',
    password: 'password',
  });

  expect(await activePage.evaluate(() => (window as typeof window & { loginClicks: number }).loginClicks)).toBe(1);
  await expect(activePage.getByLabel('Username')).toHaveValue('tester');
  await expect(activePage.getByLabel('Password')).toHaveValue('password');
  expect(activePage.url()).toContain('#/ready');
});

test('login helper does not treat generic workbench text as authenticated while the login form is visible', async ({ page }) => {
  await page.setContent(`
    <input aria-label="Username" />
    <input aria-label="Password" type="password" />
    <button id="login">Login</button>
    <p>Workbench</p>
    <script>
      window.loginClicks = 0;
      document.querySelector('#login').addEventListener('click', () => {
        window.loginClicks += 1;
        window.history.replaceState({}, '', '#/workbench');
      });
    </script>
  `);

  const activePage = await loginWithFields(page, {
    username: 'tester',
    password: 'password',
  });

  expect(await activePage.evaluate(() => (window as typeof window & { loginClicks: number }).loginClicks)).toBe(1);
  await expect(activePage.getByLabel('Username')).toHaveValue('tester');
  await expect(activePage.getByLabel('Password')).toHaveValue('password');
  expect(activePage.url()).toContain('#/workbench');
});

test('login helper reloads a transient blank root shell before resolving the login form', async ({ page }) => {
  let documentRequests = 0;
  await page.route('http://login.test/**', async (route) => {
    documentRequests += 1;
    if (documentRequests <= 2) {
      await route.fulfill({ contentType: 'text/html', body: '<html><body></body></html>' });
      return;
    }
    await route.fulfill({
      contentType: 'text/html',
      body: `
        <input aria-label="Username" />
        <input aria-label="Password" type="password" />
        <button id="login">Login</button>
        <script>
          document.querySelector('#login').addEventListener('click', () => {
            window.history.replaceState({}, '', '#/workbench');
          });
        </script>
      `,
    });
  });
  await page.goto('http://login.test/#/');

  const activePage = await loginWithFields(page, {
    username: 'tester',
    password: 'password',
  });

  expect(documentRequests).toBe(3);
  expect(activePage.url()).toContain('#/workbench');
});

test('login helper does not accept a transiently hidden login form without a URL transition', async ({ page }) => {
  await page.setContent(`
    <section id="login-form">
      <input aria-label="Username" />
      <input aria-label="Password" type="password" />
      <button id="login">Login</button>
    </section>
    <script>
      window.history.replaceState({}, '', '#/login');
      document.querySelector('#login').addEventListener('click', () => {
        document.querySelector('#login-form').hidden = true;
        setTimeout(() => window.history.replaceState({}, '', '#/workbench'), 750);
      });
    </script>
  `);

  const activePage = await loginWithFields(page, {
    username: 'tester',
    password: 'password',
  });

  expect(activePage.url()).toContain('#/workbench');
});
