import { test } from '@playwright/test';
import { expectPageOrPanelContains, expectPageOrPanelNotContains } from './helpers';

test('content assertions ignore presentation spacing between Chinese characters', async ({ page }) => {
  await page.setContent(`
    <main>
      <button>搜 索</button>
      <button>清 空</button>
      <label>发 件 人 姓 名 <input /></label>
    </main>
  `);

  await expectPageOrPanelContains(page, ['搜索', '清空', '发件人姓名'], { timeout: 1000 });
});

test('content assertions include visible accessible names of controls', async ({ page }) => {
  await page.setContent(`
    <main>
      <h1>User review list</h1>
      <button aria-label="Previous page" disabled></button>
    </main>
  `);

  await expectPageOrPanelContains(page, ['User review list', 'Previous page'], { timeout: 1000 });
});

test('negative content assertion passes only while forbidden text is absent', async ({ page }) => {
  await page.setContent('<main><h1>User review list</h1><table><tr><th>Request ID</th></tr></table></main>');

  await expectPageOrPanelNotContains(page, ['Blocking error'], { timeout: 200 });
});
