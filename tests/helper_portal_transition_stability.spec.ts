import { test, expect } from '@playwright/test';
import { clickTextAndMaybeSwitchPage } from './helpers';

test('portal selection waits for a delayed transition away from the login URL', async ({ page }) => {
  await page.goto('about:blank#/login');
  await page.setContent(`
    <section id="chooser">
      <h2>Choose portal</h2>
      <button id="government">Government Portal</button>
    </section>
    <section id="login-surface" hidden>
      <input type="password" />
      <button>Login</button>
    </section>
    <main id="business" hidden>Workbench</main>
    <script>
      document.querySelector('#government').addEventListener('click', () => {
        document.querySelector('#chooser').hidden = true;
        document.querySelector('#login-surface').hidden = false;
        setTimeout(() => {
          window.history.replaceState({}, '', '#/workbench');
          document.querySelector('#login-surface').hidden = true;
          document.querySelector('#business').hidden = false;
        }, 300);
      });
    </script>
  `);

  const activePage = await clickTextAndMaybeSwitchPage(page, 'Government Portal', {
    newPageTimeout: 50,
    timeout: 2000,
  });

  await expect(activePage).toHaveURL(/#\/workbench$/);
  await expect(activePage.getByText('Workbench')).toBeVisible();
});
