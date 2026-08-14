import { expect, test } from '@playwright/test';
import { clickTextAndMaybeSwitchPage } from './helpers';

test('intercepts window.print without opening the native preview', async ({ page }) => {
  const previousPrintMode = process.env.RUNNER_PRINT_MODE;
  process.env.RUNNER_PRINT_MODE = 'intercept';
  try {
    await page.setContent(`
      <button onclick="window.print(); document.body.dataset.clicked = 'ticket'">出票并打印</button>
    `);

    const activePage = await clickTextAndMaybeSwitchPage(page, '出票并打印', {
      timeout: 3000,
      newPageTimeout: 100,
    });

    expect(activePage).toBe(page);
    await expect(page.locator('body')).toHaveAttribute('data-clicked', 'ticket');
    await expect(page.context().pages()).toHaveLength(1);
  } finally {
    if (previousPrintMode === undefined) {
      delete process.env.RUNNER_PRINT_MODE;
    } else {
      process.env.RUNNER_PRINT_MODE = previousPrintMode;
    }
  }
});

test('intercepts print invoked by a newly opened child page', async ({ page }) => {
  const previousPrintMode = process.env.RUNNER_PRINT_MODE;
  process.env.RUNNER_PRINT_MODE = 'intercept';
  try {
    await page.setContent(`
      <button id="open-print-window">Open print window</button>
      <script>
        document.getElementById('open-print-window').addEventListener('click', () => {
          const child = window.open('about:blank', '_blank');
          child.document.write('<button id="print" onclick="window.print(); document.body.dataset.printed=\'yes\'">Print</button>');
          child.document.close();
          setTimeout(() => child.document.getElementById('print')?.click(), 0);
        });
      </script>
    `);

    const activePage = await clickTextAndMaybeSwitchPage(page, 'Open print window', {
      timeout: 3000,
      newPageTimeout: 1000,
    });

    expect(activePage).toBe(page);
    await expect.poll(() => page.context().pages().length).toBe(1);
  } finally {
    if (previousPrintMode === undefined) {
      delete process.env.RUNNER_PRINT_MODE;
    } else {
      process.env.RUNNER_PRINT_MODE = previousPrintMode;
    }
  }
});
