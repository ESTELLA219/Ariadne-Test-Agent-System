import { expect, test } from '@playwright/test';
import { searchByLabel } from './helpers';

test('re-resolves a search field when its accessible name changes', async ({ page }) => {
  await page.setContent(`
    <form id="search-form" action="/search">
      <input id="kw" name="wd" aria-label="old rotating suggestion" />
      <button type="submit">Search</button>
    </form>
    <script>
      document.querySelector('#search-form').addEventListener('submit', (event) => {
        event.preventDefault();
        event.currentTarget.dataset.submitted = 'yes';
      });
    </script>
  `);
  await page.locator('#kw').evaluate((element) => {
    element.setAttribute('aria-label', 'new rotating suggestion');
  });

  await searchByLabel(page, {
    label: 'old rotating suggestion',
    value: 'stable query',
    timeout: 1500,
  });

  await expect(page.locator('#kw')).toHaveValue('stable query');
  await expect(page.locator('#search-form')).toHaveAttribute('data-submitted', 'yes');
});

test('does not confuse a login field with a structurally identified search field', async ({ page }) => {
  await page.setContent(`
    <form id="login-form">
      <label for="account">Account</label>
      <input id="account" name="username" autocomplete="username" />
    </form>
    <form id="search-form" action="/catalog/search">
      <input id="catalog-term" aria-label="today dynamic recommendation" />
      <button type="submit">Search</button>
    </form>
    <script>
      document.querySelector('#search-form').addEventListener('submit', (event) => event.preventDefault());
    </script>
  `);

  await searchByLabel(page, {
    label: 'yesterday dynamic recommendation',
    value: 'camera',
    timeout: 1500,
  });

  await expect(page.locator('#catalog-term')).toHaveValue('camera');
  await expect(page.locator('#account')).toHaveValue('');
});

test('preserves an existing stable visible label', async ({ page }) => {
  await page.setContent(`
    <label for="catalog">Catalog keyword</label>
    <input id="catalog" />
    <textarea aria-label="Notes"></textarea>
  `);

  await searchByLabel(page, {
    label: 'Catalog keyword',
    value: 'lens',
    timeout: 1500,
  });

  await expect(page.locator('#catalog')).toHaveValue('lens');
  await expect(page.getByLabel('Notes')).toHaveValue('');
});

test('refuses to guess when multiple weak candidates are equally plausible', async ({ page }) => {
  await page.setContent(`
    <main>
      <div><input id="first" /></div>
      <div><input id="second" /></div>
      <button type="button">Search</button>
    </main>
  `);

  await expect(
    searchByLabel(page, {
      label: 'stale dynamic text',
      value: 'must not be entered',
      timeout: 300,
    }),
  ).rejects.toThrow(/unique high-confidence candidate|\u7a33\u5b9a\u8bc6\u522b/);

  await expect(page.locator('#first')).toHaveValue('');
  await expect(page.locator('#second')).toHaveValue('');
});

test('verifies the same existing business value appears in search results', async ({ page }) => {
  await page.setContent(`
    <form id="application-filter" role="search">
      <label for="application-id">Application ID</label>
      <input id="application-id" name="query" />
      <button type="submit">Search</button>
    </form>
    <table><tbody id="results"></tbody></table>
    <script>
      document.querySelector('#application-filter').addEventListener('submit', (event) => {
        event.preventDefault();
        const value = document.querySelector('#application-id').value;
        document.querySelector('#results').innerHTML = '<tr><td>' + value + '</td></tr>';
      });
    </script>
  `);

  await searchByLabel(page, {
    label: 'Application ID',
    value: 'APP-20260731-001',
    expectedResult: 'APP-20260731-001',
    timeout: 1500,
  });

  await expect(page.locator('#application-id')).toHaveValue('APP-20260731-001');
  await expect(page.locator('#results')).toContainText('APP-20260731-001');
});

test('reports a structured postcondition failure when an existing value has no result', async ({ page }) => {
  await page.setContent(`
    <form id="person-filter" role="search">
      <label for="person-name">姓名</label>
      <input id="person-name" name="query" />
      <button type="submit">查询</button>
    </form>
    <div id="results">无匹配记录</div>
    <script>
      document.querySelector('#person-filter').addEventListener('submit', (event) => event.preventDefault());
    </script>
  `);

  await expect(
    searchByLabel(page, {
      label: '姓名',
      value: '张三',
      expectedResult: '张三',
      timeout: 300,
    }),
  ).rejects.toThrow(/POSTCONDITION_FAILED|结果区域未出现同一业务值/);

  await expect(page.locator('#person-name')).toHaveValue('张三');
});
