import { expect, test } from '@playwright/test';
import { searchAndSelectResult } from './helpers/searchSelection';

test('search selects the real clickable same-name result and verifies state change', async ({ page }) => {
  await page.setContent(`
    <input placeholder="输入关键字进行搜索" />
    <div id="results" hidden>
      <div>乡村文旅</div>
      <div id="entry" style="cursor:pointer">乡村文旅</div>
    </div>
    <main id="main">应用入口</main>
    <script>
      const input = document.querySelector('input');
      input.addEventListener('input', () => { document.querySelector('#results').hidden = false; });
      document.querySelector('#entry').addEventListener('click', () => {
        document.querySelector('#main').textContent = '乡村文旅业务首页';
        document.querySelector('#results').remove();
      });
    </script>
  `);

  const activePage = await searchAndSelectResult(page, {
    label: '输入关键字进行搜索',
    value: '乡村文旅',
    resultText: '乡村文旅',
    timeout: 5000,
  });

  await expect(activePage.getByText('乡村文旅业务首页')).toBeVisible();
});

test('search follows a target page that opens after a slow popup delay', async ({ page }) => {
  await page.setContent(`
    <input placeholder="Search" />
    <div id="results" hidden><div id="entry" style="cursor:pointer">Target app</div></div>
    <main id="main">Application chooser</main>
    <script>
      const input = document.querySelector('input');
      input.addEventListener('input', () => { document.querySelector('#results').hidden = false; });
      document.querySelector('#entry').addEventListener('click', () => {
        setTimeout(() => {
          const popup = window.open('about:blank', '_blank');
          if (popup) popup.document.write('<main>Target app home</main>');
        }, 1800);
      });
    </script>
  `);

  const activePage = await searchAndSelectResult(page, {
    label: 'Search',
    value: 'Target app',
    resultText: 'Target app',
    timeout: 7000,
  });

  expect(activePage).not.toBe(page);
  await expect(activePage.getByText('Target app home')).toBeVisible();
});

test('search accepts a synchronous same-page hash navigation', async ({ page }) => {
  await page.setContent(`
    <input aria-label="Search" />
    <div id="results" hidden>
      <a href="#selected" style="cursor:pointer">Target app</a>
    </div>
    <script>
      document.querySelector('input').addEventListener('input', () => {
        document.querySelector('#results').hidden = false;
      });
    </script>
  `);

  const activePage = await searchAndSelectResult(page, {
    label: 'Search',
    value: 'Target app',
    resultText: 'Target app',
    timeout: 5000,
  });

  expect(activePage).toBe(page);
  await expect(activePage).toHaveURL(/#selected$/);
});

test('search does not accept a transient same-page change before a delayed popup', async ({ page }) => {
  await page.setContent(`
    <input placeholder="Search" />
    <div id="results" hidden><div id="entry" style="cursor:pointer">Target app</div></div>
    <main id="main">Application chooser</main>
    <script>
      const input = document.querySelector('input');
      input.addEventListener('input', () => { document.querySelector('#results').hidden = false; });
      document.querySelector('#entry').addEventListener('click', () => {
        // The workbench changes its loading text immediately, but the target
        // page is opened only after the slow platform navigation completes.
        document.querySelector('#main').textContent = 'Loading target app';
        setTimeout(() => {
          const popup = window.open('about:blank', '_blank');
          if (popup) popup.document.write('<main>Target app home</main>');
        }, 5500);
      });
    </script>
  `);

  const activePage = await searchAndSelectResult(page, {
    label: 'Search',
    value: 'Target app',
    resultText: 'Target app',
    timeout: 12000,
  });

  expect(activePage).not.toBe(page);
  await expect(activePage.getByText('Target app home')).toBeVisible();
});

test('search result selection stops before downstream assertions when click makes no progress', async ({ page }) => {
  await page.setContent(`
    <input placeholder="输入关键字进行搜索" />
    <div id="results" hidden>
      <div style="cursor:pointer">乡村文旅</div>
    </div>
    <script>
      document.querySelector('input').addEventListener('input', () => {
        document.querySelector('#results').hidden = false;
      });
    </script>
  `);

  await expect(
    searchAndSelectResult(page, {
      label: '输入关键字进行搜索',
      value: '乡村文旅',
      resultText: '乡村文旅',
      timeout: 2500,
    }),
  ).rejects.toThrow(/页面仍无可验证变化|页面没有发生可验证变化/);
});
