import { expect, test } from '@playwright/test';
import { observePageWarnings } from './helpers/pageWarnings';

test('non-blocking page warning does not stop a working flow', async ({ page }) => {
  await page.setContent(`
    <div role="alert">服务异常：部分推荐内容加载失败</div>
    <button id="continue">继续查看订单</button>
    <div id="result"></div>
    <script>
      document.querySelector('#continue').addEventListener('click', () => {
        document.querySelector('#result').textContent = '订单页面可正常操作';
      });
    </script>
  `);

  const warnings = await observePageWarnings(page);
  expect(warnings).toContain('页面出现非阻断性提示“服务异常”');
  expect(warnings).toContain('页面出现非阻断性提示“加载失败”');

  await page.getByRole('button', { name: '继续查看订单' }).click();
  await expect(page.getByText('订单页面可正常操作')).toBeVisible();
  expect(await observePageWarnings(page)).toEqual([]);
});

test('normal page produces no warning', async ({ page }) => {
  await page.setContent('<button>订单管理</button>');
  expect(await observePageWarnings(page)).toEqual([]);
});
