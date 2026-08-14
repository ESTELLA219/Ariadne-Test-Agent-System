import { test, expect } from '@playwright/test';
import { clickTextAndMaybeSwitchPage, loginWithFields } from './helpers';

test('same-URL portal chooser is completed before the login URL assertion', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <section id="login-surface">
      <input aria-label="Username" />
      <input aria-label="Password" type="password" />
      <button id="login">Login</button>
    </section>
    <section id="chooser" hidden>
      <h2>请选择门户</h2>
      <button id="government">政务门户</button>
      <button>运营门户</button>
    </section>
    <main id="business" hidden>订单管理</main>
    <script>
      document.querySelector('#login').addEventListener('click', () => {
        document.querySelector('#chooser').hidden = false;
      });
      document.querySelector('#government').addEventListener('click', () => {
        location.hash = '/workbench';
        document.querySelector('#chooser').hidden = true;
        document.querySelector('#business').hidden = false;
      });
    </script>
  `);

  let activePage = page;
  activePage = await loginWithFields(activePage, {
    username: 'local-test-account',
    password: 'local-test-password',
  });

  await expect(activePage).toHaveURL(/#\/login$/);
  await expect(activePage.getByText('请选择门户')).toBeVisible();

  activePage = await clickTextAndMaybeSwitchPage(activePage, '政务门户');

  await expect(activePage).not.toHaveURL(/#\/login$/);
  await expect(activePage.getByText('订单管理')).toBeVisible();
});
