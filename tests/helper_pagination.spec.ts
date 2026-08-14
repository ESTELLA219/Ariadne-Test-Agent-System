import { expect, test } from '@playwright/test';
import { clickPaginationPage } from './helpers';

test('pagination helper selects the requested semantic page number', async ({ page }) => {
  await page.setContent(`
    <nav class="el-pagination" aria-label="pagination">
      <button aria-label="第 1 页" aria-current="page">1</button>
      <button aria-label="第 2 页">2</button>
    </nav>
    <script>
      for (const button of document.querySelectorAll('button')) {
        button.addEventListener('click', () => {
          document.querySelector('[aria-current="page"]')?.removeAttribute('aria-current');
          button.setAttribute('aria-current', 'page');
        });
      }
    </script>
  `);

  await clickPaginationPage(page, 2, { timeout: 1000 });

  await expect(page.getByRole('button', { name: '第 2 页' })).toHaveAttribute('aria-current', 'page');
});
