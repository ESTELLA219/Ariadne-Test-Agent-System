import { expect, test } from '@playwright/test';
import {
  clickSidebarItem,
  clickTableRowAction,
  clickTextAndMaybeSwitchPage,
  captureOrderNumber,
  createRunContext,
  expandSidebarGroup,
  requireRunContextValue,
  setRunContextValue,
  STRUCTURED_FAILURE_PREFIX,
} from './helpers';

test('sidebar navigation ignores duplicate page-name text and verifies URL plus unique marker', async ({ page }) => {
  const pageName = '\u7edf\u4e00\u8ba2\u5355';
  const uniqueMarker = '\u5168\u90e8\u8ba2\u5355';
  await page.setContent(`
    <aside aria-label="sidebar">
      <button id="unified-order-menu" role="menuitem">${pageName}</button>
    </aside>
    <nav aria-label="breadcrumb"><span>${pageName}</span></nav>
    <div role="tab">${pageName}</div>
    <main><h1>${uniqueMarker}</h1></main>
    <script>
      document.querySelector('#unified-order-menu').addEventListener('click', () => {
        history.pushState({}, '', '#/unified-order');
      });
    </script>
  `);

  await clickSidebarItem(page, {
    name: pageName,
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    expectedUrlContains: 'unified-order',
    expectedText: uniqueMarker,
    timeout: 1000,
  });

  await expect(page).toHaveURL(/unified-order/);
  await expect(page.getByRole('main')).toContainText(uniqueMarker);
});

test('visible exact 订单 menuitem wins over hidden 订单管理', async ({ page }) => {
  await page.setContent(`
    <style>.hidden-template { display: none; }</style>
    <aside aria-label="左侧栏">
      <div class="hidden-template" role="menuitem">订单管理</div>
      <button id="orders" role="menuitem" aria-expanded="false">订单</button>
      <button id="unified" role="menuitem" style="display:none">统一订单</button>
    </aside>
    <script>
      document.querySelector('#orders').addEventListener('click', (event) => {
        event.currentTarget.setAttribute('aria-expanded', 'true');
        document.querySelector('#unified').style.display = 'block';
        document.body.dataset.clicked = 'orders';
      });
    </script>
  `);

  await expandSidebarGroup(page, {
    name: '订单',
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    expectedChild: '统一订单',
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked', 'orders');
  await expect(page.getByRole('menuitem', { name: '统一订单', exact: true })).toBeVisible();
});

test('same-name sidebar parent and child are resolved by hierarchy rather than DOM order', async ({ page }) => {
  const label = '投诉建议';
  await page.setContent(`
    <aside aria-label="sidebar">
      <ul role="menubar">
        <li id="complaint-group">
          <button id="complaint-parent" role="menuitem" aria-expanded="false">${label}</button>
          <ul id="complaint-submenu" role="menu" hidden>
            <li><button id="complaint-child" role="menuitem">${label}</button></li>
          </ul>
        </li>
      </ul>
    </aside>
    <main>首页仪表盘</main>
    <script>
      document.querySelector('#complaint-parent').addEventListener('click', () => {
        document.querySelector('#complaint-parent').setAttribute('aria-expanded', 'true');
        document.querySelector('#complaint-submenu').hidden = false;
      });
      document.querySelector('#complaint-child').addEventListener('click', () => {
        document.body.dataset.clicked = 'complaint-child';
      });
    </script>
  `);

  await expandSidebarGroup(page, {
    name: label,
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    expectedChild: label,
    timeout: 1000,
  });
  await clickSidebarItem(page, {
    name: label,
    parentName: label,
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    timeout: 1000,
  });

  await expect(page.locator('#complaint-parent')).toHaveAttribute('aria-expanded', 'true');
  await expect(page.locator('body')).toHaveAttribute('data-clicked', 'complaint-child');
});

test('two visible 订单 candidates return LOCATOR_AMBIGUOUS instead of first()', async ({ page }) => {
  await page.setContent(`
    <aside aria-label="左侧栏">
      <button role="menuitem" data-candidate="one">订单</button>
      <button role="menuitem" data-candidate="two">订单</button>
    </aside>
  `);

  const error = await expandSidebarGroup(page, {
    name: '订单',
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    timeout: 300,
  }).catch((reason: Error) => reason);

  expect(String(error)).toContain(STRUCTURED_FAILURE_PREFIX);
  expect(String(error)).toContain('LOCATOR_AMBIGUOUS');
});

test('view-detail alias clicks 详情 inside the context-matched order row after sorting changes', async ({ page }) => {
  await page.setContent(`
    <table>
      <thead><tr><th>订单号</th><th>操作</th></tr></thead>
      <tbody>
        <tr><td>ORDER-Y</td><td><button data-order="ORDER-Y">详情</button></td></tr>
        <tr><td>ORDER-X</td><td><button data-order="ORDER-X">详情</button></td></tr>
      </tbody>
    </table>
    <section id="detail" role="main"></section>
    <script>
      document.querySelectorAll('button[data-order]').forEach((button) => {
        button.addEventListener('click', (event) => {
          const order = event.currentTarget.dataset.order;
          document.querySelector('#detail').textContent = '订单详情 ' + order;
          document.body.dataset.clickedOrder = order;
        });
      });
    </script>
  `);
  const runContext = createRunContext();
  setRunContextValue(runContext, 'createdOrderNumber', 'ORDER-X');

  await clickTableRowAction(page, {
    rowText: requireRunContextValue(runContext, 'createdOrderNumber'),
    actionSemantic: 'view-detail',
    acceptedActionNames: ['详情', '查看详情', '查看'],
    columnHint: '操作',
    runContext,
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'ORDER-X');
  await expect(page.getByRole('main')).toContainText('ORDER-X');
});

test('missing createdOrderNumber returns BUSINESS_CONTEXT_MISSING', async () => {
  const runContext = createRunContext();
  let error: Error | null = null;
  try {
    requireRunContextValue(runContext, 'createdOrderNumber');
  } catch (reason) {
    error = reason as Error;
  }

  expect(error).not.toBeNull();
  expect(String(error)).toContain(STRUCTURED_FAILURE_PREFIX);
  expect(String(error)).toContain('BUSINESS_CONTEXT_MISSING');
});

test('created order number is captured into Run Context for later pages', async ({ page }) => {
  await page.setContent('<main><p>订单号：ORDER-20260721-X</p></main>');
  const runContext = createRunContext();

  const captured = await captureOrderNumber(page, runContext, { label: '订单号' });

  expect(captured).toBe('ORDER-20260721-X');
  expect(requireRunContextValue(runContext, 'createdOrderNumber')).toBe('ORDER-20260721-X');
});

test('fallback text click rejects multiple visible candidates', async ({ page }) => {
  await page.setContent(`
    <button data-candidate="one">查看</button>
    <button data-candidate="two">查看</button>
  `);

  const error = await clickTextAndMaybeSwitchPage(page, '查看', {
    timeout: 300,
    newPageTimeout: 50,
  }).catch((reason: Error) => reason);

  expect(String(error)).toContain('LOCATOR_AMBIGUOUS');
  await expect(page.locator('[data-candidate]')).toHaveCount(2);
});

test('scoped allowAny clicks the first duplicate action only inside the message-list region', async ({ page }) => {
  const scopeText = '\u6d88\u606f\u5217\u8868';
  const actionText = '\u67e5\u770b';
  await page.setContent(`
    <section aria-labelledby="other-heading">
      <h2 id="other-heading">\u5176\u4ed6\u533a\u57df</h2>
      <button data-target="outside">${actionText}</button>
    </section>
    <section aria-labelledby="messages-heading">
      <h2 id="messages-heading">${scopeText}</h2>
      <button data-target="message-first">${actionText}</button>
      <button data-target="message-second">${actionText}</button>
    </section>
    <script>
      document.body.dataset.outsideClicks = '0';
      document.body.dataset.secondClicks = '0';
      document.querySelectorAll('[data-target]').forEach((button) => {
        button.addEventListener('click', (event) => {
          const target = event.currentTarget.dataset.target;
          document.body.dataset.clicked = target;
          if (target === 'outside') {
            document.body.dataset.outsideClicks = String(Number(document.body.dataset.outsideClicks) + 1);
          }
          if (target === 'message-second') {
            document.body.dataset.secondClicks = String(Number(document.body.dataset.secondClicks) + 1);
          }
          history.pushState({}, '', '#/' + target);
        });
      });
    </script>
  `);

  const activePage = await clickTextAndMaybeSwitchPage(page, actionText, {
    scopeText,
    allowAny: true,
    timeout: 1000,
    newPageTimeout: 50,
  });

  expect(activePage).toBe(page);
  await expect(page).toHaveURL(/#\/message-first$/);
  await expect(page.locator('body')).toHaveAttribute('data-clicked', 'message-first');
  await expect(page.locator('body')).toHaveAttribute('data-outside-clicks', '0');
  await expect(page.locator('body')).toHaveAttribute('data-second-clicks', '0');
});
