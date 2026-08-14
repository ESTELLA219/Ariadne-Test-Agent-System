import { expect, test } from '@playwright/test';
import {
  closeModal,
  clickMenuItem,
  clickTableRowAction,
  clickTextAndMaybeSwitchPage,
  expectModalClosed,
  expectModalOpen,
  expectPageOrPanelContains,
} from './helpers';

test('button and menu matching ignore presentation-only character spacing', async ({ page }) => {
  await page.setContent(`
    <nav><button id="menu" role="menuitem">投 诉 建 议</button></nav>
    <main><button id="view">查 看</button></main>
    <script>
      document.querySelector('#menu').addEventListener('click', () => document.body.dataset.menu = 'clicked');
      document.querySelector('#view').addEventListener('click', () => document.body.dataset.view = 'clicked');
    </script>
  `);

  await clickMenuItem(page, '投诉建议', 1000);
  await clickTextAndMaybeSwitchPage(page, '查看', { timeout: 1000, newPageTimeout: 50 });

  await expect(page.locator('body')).toHaveAttribute('data-menu', 'clicked');
  await expect(page.locator('body')).toHaveAttribute('data-view', 'clicked');
});

test('title and modal assertions ignore presentation-only character spacing', async ({ page }) => {
  await page.setContent(`
    <main><h1>投 诉 建 议</h1></main>
    <section id="dialog" role="dialog"><h2>查 看 详 情</h2><button id="close">关 闭</button></section>
    <script>
      document.querySelector('#close').addEventListener('click', () => {
        document.querySelector('#dialog').style.display = 'none';
      });
    </script>
  `);

  await expectPageOrPanelContains(page, '投诉建议', { timeout: 1000 });
  await expectModalOpen(page, { title: '查看详情', timeout: 1000 });
  await closeModal(page, { title: '查看详情', timeout: 1000 });
  await expectModalClosed(page, { title: '查看详情', timeout: 1000 });
});

test('table row action keeps exact row scope while ignoring action display spacing', async ({ page }) => {
  await page.setContent(`
    <table>
      <thead><tr><th>序号</th><th>名称</th><th>操作</th></tr></thead>
      <tbody>
        <tr><td>6</td><td>其他场所</td><td><button data-row="6">查 看</button></td></tr>
        <tr><td>7</td><td>目标场所</td><td><button data-row="7">查 看</button></td></tr>
      </tbody>
    </table>
    <script>
      document.querySelectorAll('button[data-row]').forEach((button) => {
        button.addEventListener('click', (event) => {
          document.body.dataset.clickedRow = event.currentTarget.dataset.row;
        });
      });
    </script>
  `);

  await clickTableRowAction(page, {
    rowMatch: { type: 'column-value', column: '序号', operator: 'equals', value: '7' },
    actionSemantic: 'view-detail',
    acceptedActionNames: ['查看', '详情', '查看详情'],
    columnHint: '操作',
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-row', '7');
});
