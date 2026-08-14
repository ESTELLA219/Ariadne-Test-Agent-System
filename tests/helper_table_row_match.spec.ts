import { expect, test } from '@playwright/test';
import { STRUCTURED_FAILURE_PREFIX } from './helpers/diagnostics';
import { clickTableRowAction } from './helpers/table';

const TABLE_METADATA_PREFIX = 'AGENT_TABLE_ROW_MATCH:';

function elementPlusOrdersTable(): string {
  const rows = Array.from({ length: 10 }, (_, offset) => {
    const serial = offset + 1;
    return `
      <tr data-row-key="ORDER-006-${serial}">
        <td>${serial}</td>
        <td>ORDER-006-${serial}</td>
        <td>2026-06-${String(serial).padStart(2, '0')} 16:06</td>
        <td>${serial === 6 ? '待处理' : '已完成'}</td>
        <td></td>
      </tr>`;
  }).join('');
  const fixedRows = Array.from({ length: 10 }, (_, offset) => {
    const serial = offset + 1;
    return `
      <tr data-row-key="ORDER-006-${serial}">
        <td><button data-fixed-order="ORDER-006-${serial}">详情</button></td>
      </tr>`;
  }).join('');
  return `
    <h2>统一订单</h2>
    <div class="el-table" id="orders">
      <div class="el-table__inner-wrapper">
        <div class="el-table__header-wrapper">
          <table><thead><tr><th>序号</th><th>订单号</th><th>创建时间</th><th>状态</th><th>操作</th></tr></thead></table>
        </div>
        <div class="el-table__body-wrapper">
          <table><tbody>${rows}</tbody></table>
        </div>
      </div>
      <div class="el-table__fixed-right">
        <div class="el-table__fixed-body-wrapper">
          <table><tbody>${fixedRows}</tbody></table>
        </div>
      </div>
    </div>
    <output id="clicked"></output>
    <script>
      document.querySelectorAll('[data-fixed-order]').forEach((button) => {
        button.addEventListener('click', (event) => {
          const order = event.currentTarget.dataset.fixedOrder;
          document.body.dataset.clickedOrder = order;
          document.querySelector('#clicked').textContent = order;
        });
      });
    </script>`;
}

function nativeTable(rows: string): string {
  return `
    <table>
      <thead><tr><th>序号</th><th>订单号</th><th>状态</th><th>客户</th><th>操作</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <output id="clicked"></output>
    <script>
      document.querySelectorAll('button[data-order]').forEach((button) => {
        button.addEventListener('click', (event) => {
          const order = event.currentTarget.dataset.order;
          document.body.dataset.clickedOrder = order;
          document.querySelector('#clicked').textContent = order;
        });
      });
    </script>`;
}

function diagnosticFrom(error: unknown): Record<string, unknown> {
  const text = String(error);
  const start = text.indexOf(STRUCTURED_FAILURE_PREFIX);
  expect(start).toBeGreaterThanOrEqual(0);
  return JSON.parse(text.slice(start + STRUCTURED_FAILURE_PREFIX.length));
}

test('legacy serial 6 matches only the 序号 column and clicks its associated fixed action row', async ({ page }) => {
  const metadata: Array<Record<string, unknown>> = [];
  const originalConsoleInfo = console.info;
  console.info = (...args: unknown[]) => {
    const text = String(args[0] || '');
    if (text.startsWith(TABLE_METADATA_PREFIX)) metadata.push(JSON.parse(text.slice(TABLE_METADATA_PREFIX.length)));
    originalConsoleInfo(...args);
  };
  await page.setContent(elementPlusOrdersTable());

  try {
    await clickTableRowAction(page, {
      serial: '6',
      actionText: '详情',
      columnHint: '操作',
      tableHint: '统一订单',
      timeout: 1000,
    });
  } finally {
    console.info = originalConsoleInfo;
  }

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'ORDER-006-6');
  expect(metadata).toHaveLength(1);
  expect(metadata[0]).toMatchObject({
    match: {
      type: 'column-value',
      columns: ['序号'],
      conditions: [{ column: '序号', operator: 'equals', value: '6' }],
      exact: true,
      legacy: true,
    },
    logical_candidate_count: 1,
    dom_clone_count: 1,
    dom_candidate_count: 2,
    logical_position: 6,
    column_values: { 序号: '6', 订单号: 'ORDER-006-6' },
  });
});

test('business-key exact match selects the requested order number', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>1</td><td>ORDER-006-A</td><td>待处理</td><td>甲</td><td><button data-order="ORDER-006-A">详情</button></td></tr>
    <tr><td>2</td><td>ORDER-006-B</td><td>待处理</td><td>乙</td><td><button data-order="ORDER-006-B">详情</button></td></tr>
  `));

  await clickTableRowAction(page, {
    rowMatch: { type: 'business-key', column: '订单号', operator: 'equals', value: 'ORDER-006-B' },
    actionSemantic: 'view-detail',
    columnHint: '操作',
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'ORDER-006-B');
});

test('multi-column match requires all target column conditions', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>1</td><td>ORDER-006-A</td><td>待处理</td><td>甲</td><td><button data-order="ORDER-006-A">详情</button></td></tr>
    <tr><td>2</td><td>ORDER-006-B</td><td>待处理</td><td>乙</td><td><button data-order="ORDER-006-B">详情</button></td></tr>
    <tr><td>3</td><td>ORDER-006-C</td><td>已完成</td><td>乙</td><td><button data-order="ORDER-006-C">详情</button></td></tr>
  `));

  await clickTableRowAction(page, {
    rowMatch: {
      type: 'multi-column',
      conditions: [
        { column: '状态', operator: 'equals', value: '待处理' },
        { column: '客户', operator: 'equals', value: '乙' },
      ],
    },
    actionText: '详情',
    columnHint: '操作',
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'ORDER-006-B');
});

test('explicit position RowMatch selects the requested visible logical row', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>10</td><td>ORDER-A</td><td>待处理</td><td>甲</td><td><button data-order="ORDER-A">详情</button></td></tr>
    <tr><td>20</td><td>ORDER-B</td><td>待处理</td><td>乙</td><td><button data-order="ORDER-B">详情</button></td></tr>
  `));

  await clickTableRowAction(page, {
    rowMatch: { type: 'position', position: 2 },
    actionText: '详情',
    columnHint: '操作',
    timeout: 1000,
  });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'ORDER-B');
});

test('missing structured target column fails without whole-row fallback', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>6</td><td>ORDER-006</td><td>待处理</td><td>甲</td><td><button data-order="ORDER-006">详情</button></td></tr>
  `));

  const error = await clickTableRowAction(page, {
    rowMatch: { type: 'business-key', column: '不存在的订单主键', operator: 'equals', value: 'ORDER-006' },
    actionText: '详情',
    timeout: 300,
  }).catch((reason: Error) => reason);
  const diagnostic = diagnosticFrom(error);

  expect(diagnostic).toMatchObject({
    failure_type: 'TABLE_COLUMN_NOT_FOUND',
    failure_stage: 'click_table_row_action_column',
    candidate_count: 0,
    logical_candidate_count: 0,
    dom_clone_count: 0,
    original_strategy: {
      type: 'business-key',
      columns: ['不存在的订单主键'],
      exact: true,
    },
  });
  expect(String(diagnostic.message)).toContain('Available visible columns');
  await expect(page.locator('body')).not.toHaveAttribute('data-clicked-order');
});

test('logical ambiguity excludes fixed DOM clones from candidate_count', async ({ page }) => {
  await page.setContent(elementPlusOrdersTable());

  // Make two logical rows ambiguous without changing their fixed-column relationship.
  await page.locator('.el-table__body-wrapper tbody > tr').nth(4).locator('td').nth(3).evaluate((cell) => {
    cell.textContent = '待处理';
  });
  const ambiguousError = await clickTableRowAction(page, {
    rowMatch: { type: 'column-value', column: '状态', operator: 'equals', value: '待处理' },
    actionText: '详情',
    timeout: 300,
  }).catch((reason: Error) => reason);
  const diagnostic = diagnosticFrom(ambiguousError);

  expect(diagnostic).toMatchObject({
    failure_type: 'LOCATOR_AMBIGUOUS',
    candidate_count: 2,
    logical_candidate_count: 2,
    dom_clone_count: 2,
    dom_candidate_count: 4,
  });
});

test('legacy whole-row contains ambiguity is never diagnosed as exact', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>1</td><td>ORDER-6-A</td><td>待处理</td><td>甲</td><td><button data-order="ORDER-6-A">详情</button></td></tr>
    <tr><td>2</td><td>ORDER-6-B</td><td>待处理</td><td>乙</td><td><button data-order="ORDER-6-B">详情</button></td></tr>
  `));

  const error = await clickTableRowAction(page, {
    rowText: '6',
    actionText: '详情',
    timeout: 300,
  }).catch((reason: Error) => reason);
  const diagnostic = diagnosticFrom(error);

  expect(diagnostic).toMatchObject({
    failure_type: 'LOCATOR_AMBIGUOUS',
    candidate_count: 2,
    original_strategy: { type: 'whole-row-text', operator: 'contains', value: '6', exact: false },
  });
  expect((diagnostic.candidates as Array<Record<string, unknown>>).every((candidate) => candidate.exact === false)).toBeTruthy();
});

test('legacy string helper signature remains compatible', async ({ page }) => {
  await page.setContent(nativeTable(`
    <tr><td>1</td><td>LEGACY-1</td><td>待处理</td><td>甲</td><td><button data-order="LEGACY-1">详情</button></td></tr>
    <tr><td>2</td><td>LEGACY-2</td><td>待处理</td><td>乙</td><td><button data-order="LEGACY-2">详情</button></td></tr>
  `));

  await clickTableRowAction(page, 'LEGACY-2', '详情', { columnHint: '操作', timeout: 1000 });

  await expect(page.locator('body')).toHaveAttribute('data-clicked-order', 'LEGACY-2');
});
