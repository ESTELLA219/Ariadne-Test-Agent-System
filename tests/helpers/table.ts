import { expect, type Locator, type Page } from '@playwright/test';
import { resolveLocator, type LocatorCandidateSource } from './locator';
import { StructuredRunnerError, throwStructuredFailure } from './diagnostics';
import { dismissObstructiveOverlays } from './overlay';
import { snapshotRunContext, type RunContext } from './runContext';
import { displayTextExactPattern } from './textMatching';

export type RowMatchOperator = 'equals' | 'contains';

export type ColumnRowMatch = {
  type: 'column-value' | 'business-key';
  column: string;
  operator?: RowMatchOperator;
  value: string;
};

export type MultiColumnRowMatch = {
  type: 'multi-column';
  conditions: Array<{
    column: string;
    operator?: RowMatchOperator;
    value: string;
  }>;
};

export type PositionRowMatch = {
  type: 'position';
  position: number;
};

export type RowMatch = ColumnRowMatch | MultiColumnRowMatch | PositionRowMatch;

export type ClickTableRowActionOptions = {
  rowMatch?: RowMatch;
  row?: number;
  rowText?: string;
  serial?: string;
  actionText?: string;
  actionSemantic?: string;
  acceptedActionNames?: string[];
  columnHint?: string;
  tableHint?: string;
  timeout?: number;
  runContext?: RunContext;
};

type ResolvedColumnCondition = {
  column: string;
  operator: RowMatchOperator;
  value: string;
};

type ResolvedRowMatch =
  | {
      type: 'column-value' | 'business-key' | 'multi-column';
      conditions: ResolvedColumnCondition[];
      legacy: boolean;
    }
  | {
      type: 'position';
      position: number;
      legacy: boolean;
    }
  | {
      type: 'legacy-row-text';
      value: string;
      legacy: true;
    };

type TableKind = 'element-plus' | 'ant' | 'native';

type TableDescriptor = {
  root: Locator;
  kind: TableKind;
  tableIndex: number;
  headers: string[];
};

type MatchedTableRow = {
  table: TableDescriptor;
  row: Locator;
  domRowIndex: number;
  logicalPosition: number;
  logicalKey: string;
  rowKey: string;
  rowText: string;
  columnValues: Record<string, string>;
  fixedRows: Locator[];
  targetDescription: string;
};

type TableMatchResult = {
  matches: MatchedTableRow[];
  missingColumns: string[];
  availableColumns: string[];
};

const TABLE_ROOT_SELECTOR = '.el-table, .ant-table-wrapper, table';
const ELEMENT_MAIN_ROW_SELECTOR = [
  ':scope > .el-table__inner-wrapper > .el-table__body-wrapper tbody > tr',
  ':scope > .el-table__body-wrapper tbody > tr',
].join(', ');
const ANT_MAIN_ROW_SELECTOR = [
  ':scope > .ant-spin-nested-loading .ant-table-body tbody > tr',
  ':scope > .ant-spin-nested-loading .ant-table-content tbody > tr',
  ':scope > .ant-table-container .ant-table-body tbody > tr',
  ':scope > .ant-table-container .ant-table-content tbody > tr',
].join(', ');
const ELEMENT_FIXED_BODY_SELECTOR = [
  '.el-table__fixed-right .el-table__fixed-body-wrapper',
  '.el-table__fixed .el-table__fixed-body-wrapper',
  '.el-table__fixed-right tbody',
  '.el-table__fixed tbody',
].join(', ');
const ANT_FIXED_BODY_SELECTOR = [
  '.ant-table-fixed-right .ant-table-tbody',
  '.ant-table-fixed-left .ant-table-tbody',
  '.ant-table-fixed-right tbody',
  '.ant-table-fixed-left tbody',
].join(', ');
const SCROLL_CONTAINER_SELECTOR = [
  '.el-table__body-wrapper',
  '.ant-table-body',
  '.ant-table-content',
  '.el-scrollbar__wrap',
  '[class*="table" i][class*="body" i]',
].join(', ');

const ACTION_ALIASES: Record<string, string[]> = {
  'view-detail': ['详情', '查看详情', '查看'],
};
const TABLE_ROW_MATCH_PREFIX = 'AGENT_TABLE_ROW_MATCH:';

export async function clickTableRowAction(page: Page, options: ClickTableRowActionOptions): Promise<Page>;
export async function clickTableRowAction(
  page: Page,
  rowText: string,
  actionText: string,
  legacyOptions?: Omit<ClickTableRowActionOptions, 'rowText' | 'actionText'> | number,
): Promise<Page>;
export async function clickTableRowAction(
  page: Page,
  optionsOrRowText: ClickTableRowActionOptions | string,
  legacyActionText?: string,
  legacyOptions: Omit<ClickTableRowActionOptions, 'rowText' | 'actionText'> | number = {},
): Promise<Page> {
  const options = normalizeOptions(optionsOrRowText, legacyActionText, legacyOptions);
  const timeout = options.timeout ?? 10000;
  const columnHint = options.columnHint || '操作';
  const actionNames = resolvedActionNames(options);
  const actionDescription = options.actionSemantic || options.actionText || actionNames.join('/');
  const rowMatch = normalizeRowMatch(options);
  validateOptions(rowMatch, actionNames, options);

  const target = await findTableRowForAction(page, { ...options, timeout }, rowMatch, actionDescription);

  await target.row.scrollIntoViewIfNeeded().catch(() => undefined);
  await expect(target.row, target.targetDescription).toBeVisible({ timeout });
  console.info(`${TABLE_ROW_MATCH_PREFIX}${JSON.stringify(successMetadata(target, rowMatch))}`);

  const action = await findActionForMatchedRow(page, target, actionNames, actionDescription, columnHint, timeout, options);
  const newPageTimeout = Math.min(timeout, 1500);
  const popupPromise = page.waitForEvent('popup', { timeout: newPageTimeout }).catch(() => null);
  const contextPagePromise = page.context().waitForEvent('page', { timeout: newPageTimeout }).catch(() => null);
  await clickWithOverlayRetry(page, action, timeout);
  const newPage = await Promise.race([
    popupPromise,
    contextPagePromise,
    wait(newPageTimeout).then(() => null),
  ]);
  const activePage = newPage && !newPage.isClosed() ? newPage : page;
  await activePage.waitForLoadState('domcontentloaded', { timeout: Math.min(timeout, 10000) }).catch(() => undefined);
  return activePage;
}

async function findTableRowForAction(
  page: Page,
  options: ClickTableRowActionOptions & { timeout: number },
  rowMatch: ResolvedRowMatch,
  actionDescription: string,
): Promise<MatchedTableRow> {
  const deadline = Date.now() + options.timeout;

  while (Date.now() <= deadline) {
    const tables = await collectVisibleTables(page, options.tableHint);
    const rawMatches: MatchedTableRow[] = [];
    const columnFailures: Array<{ missing: string[]; available: string[] }> = [];
    for (const table of tables) {
      const result = await findVisibleTargetRows(table, rowMatch);
      rawMatches.push(...result.matches);
      if (result.missingColumns.length) {
        columnFailures.push({ missing: result.missingColumns, available: result.availableColumns });
      }
    }
    const matches = deduplicateLogicalRows(rawMatches);
    if (matches.length === 1) {
      return matches[0];
    }
    if (matches.length > 1) {
      const domCloneCount = matches.reduce((total, match) => total + match.fixedRows.length, 0);
      throwStructuredFailure({
        failure_type: 'LOCATOR_AMBIGUOUS',
        failure_stage: 'click_table_row_action_row',
        message:
          `Multiple logical table rows matched (${matches.length}); ` +
          `${domCloneCount} fixed-column DOM clone(s) were excluded from the logical count.`,
        semantic_target: rowMatchSemanticTarget(rowMatch),
        original_strategy: rowMatchStrategy(rowMatch),
        candidate_count: matches.length,
        logical_candidate_count: matches.length,
        dom_clone_count: domCloneCount,
        dom_candidate_count: matches.length + domCloneCount,
        visible_count: matches.length,
        candidates: await Promise.all(matches.map((match) => tableRowDiagnostic(match, rowMatch))),
        current_url: page.url(),
        run_context: options.runContext ? snapshotRunContext(options.runContext) : undefined,
        recommended_repair: 'add_column_business_key_or_multi_column_condition',
      });
    }

    if (tables.length > 0 && columnFailures.length === tables.length) {
      const missing = [...new Set(columnFailures.flatMap((item) => item.missing))];
      const available = [...new Set(columnFailures.flatMap((item) => item.available))];
      throwStructuredFailure({
        failure_type: 'TABLE_COLUMN_NOT_FOUND',
        failure_stage: 'click_table_row_action_column',
        message: `Target table column(s) not found: ${missing.join(', ')}. Available visible columns: ${available.join(', ') || '(none)'}.`,
        semantic_target: rowMatchSemanticTarget(rowMatch),
        original_strategy: rowMatchStrategy(rowMatch),
        candidate_count: 0,
        logical_candidate_count: 0,
        dom_clone_count: 0,
        dom_candidate_count: 0,
        visible_count: 0,
        current_url: page.url(),
        run_context: options.runContext ? snapshotRunContext(options.runContext) : undefined,
        recommended_repair: 'use_an_observed_visible_header_name_without_whole_row_fallback',
      });
    }

    const scrolled = await scrollVisibleTableBodies(tables);
    if (!scrolled) {
      await page.evaluate(() => window.scrollBy(0, Math.max(200, Math.floor(window.innerHeight * 0.7)))).catch(() => undefined);
    }
    await wait(250);
  }

  throwStructuredFailure({
    failure_type: 'TABLE_ROW_NOT_FOUND',
    failure_stage: 'click_table_row_action_row',
    message:
      `Could not find a visible logical table row for ${targetDescription(rowMatch)} and action "${actionDescription}"` +
      (options.tableHint ? ` near or containing "${options.tableHint}"` : ''),
    semantic_target: rowMatchSemanticTarget(rowMatch),
    original_strategy: rowMatchStrategy(rowMatch),
    candidate_count: 0,
    logical_candidate_count: 0,
    dom_clone_count: 0,
    dom_candidate_count: 0,
    visible_count: 0,
    current_url: page.url(),
    run_context: options.runContext ? snapshotRunContext(options.runContext) : undefined,
    recommended_repair: options.runContext
      ? 'verify_context_value_column_pagination_and_sorting'
      : 'use_observed_column_business_key_or_explicit_position',
  });
}

async function findVisibleTargetRows(
  table: TableDescriptor,
  rowMatch: ResolvedRowMatch,
): Promise<TableMatchResult> {
  const requiredColumns = rowMatch.type === 'position' || rowMatch.type === 'legacy-row-text'
    ? []
    : rowMatch.conditions.map((condition) => condition.column);
  const resolvedColumns = resolveColumnIndexes(table.headers, requiredColumns);
  if (resolvedColumns.missing.length) {
    return {
      matches: [],
      missingColumns: resolvedColumns.missing,
      availableColumns: table.headers.filter(Boolean),
    };
  }

  const rows = tableRows(table);
  const rowCount = await rows.count().catch(() => 0);
  const visibleRows: Array<{ row: Locator; domIndex: number; logicalPosition: number }> = [];
  for (let index = 0; index < rowCount; index += 1) {
    const row = rows.nth(index);
    if (!(await row.isVisible().catch(() => false))) {
      continue;
    }
    if ((await directCells(row).count().catch(() => 0)) === 0) {
      continue;
    }
    visibleRows.push({ row, domIndex: index, logicalPosition: visibleRows.length + 1 });
  }

  const matches: MatchedTableRow[] = [];
  for (const candidate of visibleRows) {
    if (await rowMatchesTarget(candidate.row, candidate.logicalPosition, rowMatch, resolvedColumns.byColumn)) {
      const columnValues = await readRowColumnValues(candidate.row, table.headers);
      const rowKey = await readRowKey(candidate.row);
      const fixedRows = await associatedFixedRows(
        table,
        candidate.row,
        rowKey,
        candidate.logicalPosition,
        visibleRows.length,
      );
      matches.push({
        table,
        row: candidate.row,
        domRowIndex: candidate.domIndex,
        logicalPosition: candidate.logicalPosition,
        logicalKey: `${table.tableIndex}:${rowKey || candidate.logicalPosition}`,
        rowKey,
        rowText: displayText(await candidate.row.innerText().catch(() => '')),
        columnValues,
        fixedRows,
        targetDescription: targetDescription(rowMatch),
      });
    }
  }

  return { matches, missingColumns: [], availableColumns: table.headers.filter(Boolean) };
}

function tableRows(table: TableDescriptor): Locator {
  if (table.kind === 'element-plus') {
    return table.root.locator(ELEMENT_MAIN_ROW_SELECTOR);
  }
  if (table.kind === 'ant') {
    return table.root.locator(ANT_MAIN_ROW_SELECTOR);
  }
  return table.root.locator(':scope > tbody > tr');
}

async function rowMatchesTarget(
  row: Locator,
  logicalPosition: number,
  rowMatch: ResolvedRowMatch,
  columnIndexes: Map<string, number>,
): Promise<boolean> {
  if (rowMatch.type === 'position') {
    return logicalPosition === rowMatch.position;
  }
  if (rowMatch.type === 'legacy-row-text') {
    return normalizeText(await row.innerText().catch(() => '')).includes(normalizeText(rowMatch.value));
  }
  const cells = directCells(row);
  for (const condition of rowMatch.conditions) {
    const index = columnIndexes.get(normalizeText(condition.column));
    if (index === undefined) {
      return false;
    }
    const value = displayText(await cells.nth(index).innerText().catch(() => ''));
    if (!matchesValue(value, condition.value, condition.operator)) {
      return false;
    }
  }
  return true;
}

async function findActionForMatchedRow(
  page: Page,
  target: MatchedTableRow,
  actionNames: string[],
  actionDescription: string,
  columnHint: string,
  timeout: number,
  options: ClickTableRowActionOptions,
): Promise<Locator> {
  const actionCell = await findActionCell(target.table, target.row, columnHint);
  const sameRowCandidates = actionCell
    ? [
        ...actionCandidates(actionCell, actionNames, 'target-row-action-cell'),
        ...actionCandidates(target.row, actionNames, 'target-row'),
      ]
    : actionCandidates(target.row, actionNames, 'target-row');

  const fixedCandidates = target.fixedRows.flatMap((fixedRow, index) =>
    actionCandidates(fixedRow, actionNames, `associated-fixed-row-${index + 1}`),
  );
  const candidates = (await hasVisibleCandidate(fixedCandidates)) ? fixedCandidates : sameRowCandidates;

  try {
    return await resolveLocator(candidates, {
      timeout,
      failureStage: 'click_table_row_action_button',
      semanticTarget: {
        type: 'table-row-action',
        row: target.targetDescription,
        semantic_action: options.actionSemantic,
        accepted_names: actionNames,
        column: columnHint,
      },
      currentUrl: page.url(),
      runContext: options.runContext ? snapshotRunContext(options.runContext) : undefined,
      recommendedRepair: 'use_action_alias_inside_unique_target_row',
    });
  } catch (error) {
    if (
      error instanceof StructuredRunnerError &&
      error.diagnostic.failure_type === 'LOCATOR_NOT_FOUND' &&
      options.actionSemantic
    ) {
      throwStructuredFailure({
        ...error.diagnostic,
        failure_type: 'TEXT_ALIAS_MISMATCH',
        message: `No visible button/link matched semantic action "${options.actionSemantic}" aliases: ${actionNames.join(', ')}.`,
        recommended_repair: 'update_action_aliases_from_visible_target_row',
      });
    }
    throw error;
  }
}

async function hasVisibleCandidate(sources: LocatorCandidateSource[]): Promise<boolean> {
  for (const source of sources) {
    const count = Math.min(await source.locator.count().catch(() => 0), 20);
    for (let index = 0; index < count; index += 1) {
      if (await source.locator.nth(index).isVisible().catch(() => false)) return true;
    }
  }
  return false;
}

function normalizeOptions(
  optionsOrRowText: ClickTableRowActionOptions | string,
  legacyActionText: string | undefined,
  legacyOptions: Omit<ClickTableRowActionOptions, 'rowText' | 'actionText'> | number,
): ClickTableRowActionOptions {
  if (typeof optionsOrRowText !== 'string') {
    return { ...optionsOrRowText };
  }
  const compatibleOptions = typeof legacyOptions === 'number' ? { row: legacyOptions } : legacyOptions;
  return {
    ...compatibleOptions,
    rowText: optionsOrRowText,
    actionText: legacyActionText,
  };
}

function normalizeRowMatch(options: ClickTableRowActionOptions): ResolvedRowMatch {
  const match = options.rowMatch;
  if (match?.type === 'position') {
    return { type: 'position', position: match.position, legacy: false };
  }
  if (match?.type === 'multi-column') {
    return {
      type: 'multi-column',
      conditions: match.conditions.map((condition) => ({
        column: condition.column.trim(),
        operator: condition.operator || 'equals',
        value: condition.value.trim(),
      })),
      legacy: false,
    };
  }
  if (match?.type === 'column-value' || match?.type === 'business-key') {
    return {
      type: match.type,
      conditions: [
        {
          column: match.column.trim(),
          operator: match.operator || 'equals',
          value: match.value.trim(),
        },
      ],
      legacy: false,
    };
  }
  if (options.serial?.trim()) {
    return {
      type: 'column-value',
      conditions: [{ column: '序号', operator: 'equals', value: options.serial.trim() }],
      legacy: true,
    };
  }
  if (options.rowText?.trim()) {
    return { type: 'legacy-row-text', value: options.rowText.trim(), legacy: true };
  }
  return { type: 'position', position: options.row || 0, legacy: true };
}

function validateOptions(
  rowMatch: ResolvedRowMatch,
  actionNames: string[],
  options: ClickTableRowActionOptions,
): void {
  if (!actionNames.length) {
    throw new Error('clickTableRowAction requires actionText, actionSemantic, or acceptedActionNames.');
  }
  if (rowMatch.type === 'position' && (!Number.isInteger(rowMatch.position) || rowMatch.position < 1)) {
    throw new Error(`Table position is 1-based. Received position=${rowMatch.position}.`);
  }
  if (rowMatch.type === 'legacy-row-text' && !rowMatch.value) {
    throw new Error('clickTableRowAction requires a non-empty row target.');
  }
  if (rowMatch.type !== 'position' && rowMatch.type !== 'legacy-row-text') {
    if (!rowMatch.conditions.length || rowMatch.conditions.some((condition) => !condition.column || !condition.value)) {
      throw new Error('Structured RowMatch requires non-empty column and value fields.');
    }
  }
  if (!options.rowMatch && options.row === undefined && !options.rowText?.trim() && !options.serial?.trim()) {
    throw new Error('clickTableRowAction requires rowMatch, row, rowText, or serial.');
  }
}

async function collectVisibleTables(page: Page, tableHint?: string): Promise<TableDescriptor[]> {
  const roots = page.locator(TABLE_ROOT_SELECTOR);
  const count = await roots.count().catch(() => 0);
  const preferred: TableDescriptor[] = [];
  const remaining: TableDescriptor[] = [];
  const normalizedHint = normalizeText(tableHint || '');
  for (let index = 0; index < count; index += 1) {
    const root = roots.nth(index);
    const kind = await root
      .evaluate((element): TableKind | null => {
        if (element.matches('.el-table')) return 'element-plus';
        if (element.matches('.ant-table-wrapper')) return 'ant';
        if (element.tagName.toLowerCase() !== 'table') return null;
        if (element.closest('.el-table, .ant-table-wrapper')) return null;
        if (element.parentElement?.closest('table')) return null;
        return 'native';
      })
      .catch(() => null);
    if (!kind || !(await root.isVisible().catch(() => false))) {
      continue;
    }
    const headers = await readVisibleHeaders(root, kind);
    const descriptor: TableDescriptor = {
      root,
      kind,
      tableIndex: preferred.length + remaining.length,
      headers,
    };
    const rootText = normalizeText(await root.innerText().catch(() => ''));
    if (normalizedHint && rootText.includes(normalizedHint)) {
      preferred.push(descriptor);
    } else {
      remaining.push(descriptor);
    }
  }
  return [...preferred, ...remaining].map((table, index) => ({ ...table, tableIndex: index }));
}

async function readVisibleHeaders(root: Locator, kind: TableKind): Promise<string[]> {
  const selector =
    kind === 'element-plus'
      ? [
          ':scope > .el-table__inner-wrapper > .el-table__header-wrapper thead tr:last-child > th',
          ':scope > .el-table__header-wrapper thead tr:last-child > th',
        ].join(', ')
      : kind === 'ant'
        ? '.ant-table-container .ant-table-thead tr:last-child > th'
        : ':scope > thead tr:last-child > th';
  const headers = root.locator(selector);
  const count = await headers.count().catch(() => 0);
  const values: string[] = [];
  for (let index = 0; index < count; index += 1) {
    values.push(displayText(await headers.nth(index).innerText().catch(() => '')));
  }
  return values;
}

function deduplicateLogicalRows(rows: MatchedTableRow[]): MatchedTableRow[] {
  const unique = new Map<string, MatchedTableRow>();
  for (const row of rows) {
    const existing = unique.get(row.logicalKey);
    if (!existing) {
      unique.set(row.logicalKey, row);
      continue;
    }
    existing.fixedRows = [...existing.fixedRows, ...row.fixedRows];
  }
  return [...unique.values()];
}

function resolveColumnIndexes(
  headers: string[],
  requestedColumns: string[],
): { byColumn: Map<string, number>; missing: string[] } {
  const byColumn = new Map<string, number>();
  const missing: string[] = [];
  for (const requested of [...new Set(requestedColumns)]) {
    const normalizedRequested = normalizeText(requested);
    const exactIndexes = headers
      .map((header, index) => ({ index, header: normalizeText(header) }))
      .filter((item) => item.header === normalizedRequested)
      .map((item) => item.index);
    const compatibleIndexes = exactIndexes.length
      ? exactIndexes
      : headers
          .map((header, index) => ({ index, header: normalizeText(header) }))
          .filter(
            (item) =>
              item.header &&
              (item.header.includes(normalizedRequested) || normalizedRequested.includes(item.header)),
          )
          .map((item) => item.index);
    if (compatibleIndexes.length !== 1) {
      missing.push(requested);
      continue;
    }
    byColumn.set(normalizedRequested, compatibleIndexes[0]);
  }
  return { byColumn, missing };
}

function directCells(row: Locator): Locator {
  return row.locator(':scope > td, :scope > th');
}

async function readRowColumnValues(row: Locator, headers: string[]): Promise<Record<string, string>> {
  const cells = directCells(row);
  const cellCount = await cells.count().catch(() => 0);
  const values: Record<string, string> = {};
  for (let index = 0; index < Math.min(headers.length, cellCount); index += 1) {
    if (headers[index]) {
      values[headers[index]] = displayText(await cells.nth(index).innerText().catch(() => ''));
    }
  }
  return values;
}

async function readRowKey(row: Locator): Promise<string> {
  for (const name of ['data-row-key', 'row-key', 'data-key', 'data-id']) {
    const value = (await row.getAttribute(name).catch(() => null))?.trim();
    if (value) return `${name}:${value}`;
  }
  return '';
}

function fixedTableRows(table: TableDescriptor): Locator {
  if (table.kind === 'element-plus') {
    return table.root.locator([
      ':scope .el-table__fixed-right .el-table__fixed-body-wrapper tbody > tr',
      ':scope .el-table__fixed .el-table__fixed-body-wrapper tbody > tr',
      ':scope .el-table__fixed-right tbody > tr',
      ':scope .el-table__fixed tbody > tr',
    ].join(', '));
  }
  if (table.kind === 'ant') {
    return table.root.locator([
      ':scope .ant-table-fixed-right .ant-table-tbody > tr',
      ':scope .ant-table-fixed-left .ant-table-tbody > tr',
      ':scope .ant-table-fixed-right tbody > tr',
      ':scope .ant-table-fixed-left tbody > tr',
    ].join(', '));
  }
  return table.root.locator(':scope > tbody[data-fixed], :scope > tbody.fixed').locator(':scope > tr');
}

async function associatedFixedRows(
  table: TableDescriptor,
  mainRow: Locator,
  rowKey: string,
  logicalPosition: number,
  mainVisibleCount: number,
): Promise<Locator[]> {
  const rows = fixedTableRows(table);
  const count = await rows.count().catch(() => 0);
  const visibleRows: Locator[] = [];
  for (let index = 0; index < count; index += 1) {
    const row = rows.nth(index);
    if ((await row.isVisible().catch(() => false)) && (await directCells(row).count().catch(() => 0)) > 0) {
      visibleRows.push(row);
    }
  }
  if (!visibleRows.length) return [];

  if (rowKey) {
    const keyed: Locator[] = [];
    for (const row of visibleRows) {
      if ((await readRowKey(row)) === rowKey) keyed.push(row);
    }
    if (keyed.length) return keyed;
  }

  const mainBox = await mainRow.boundingBox().catch(() => null);
  if (mainBox) {
    const aligned: Locator[] = [];
    const mainCenter = mainBox.y + mainBox.height / 2;
    for (const row of visibleRows) {
      const box = await row.boundingBox().catch(() => null);
      if (box && Math.abs(box.y + box.height / 2 - mainCenter) <= Math.max(3, Math.min(mainBox.height, box.height) / 3)) {
        aligned.push(row);
      }
    }
    if (aligned.length) return aligned;
  }

  if (visibleRows.length === mainVisibleCount) {
    return [visibleRows[logicalPosition - 1]].filter((row): row is Locator => Boolean(row));
  }
  return [];
}

function matchesValue(actual: string, expected: string, operator: RowMatchOperator): boolean {
  const normalizedActual = normalizeText(actual);
  const normalizedExpected = normalizeText(expected);
  return operator === 'equals'
    ? normalizedActual === normalizedExpected
    : normalizedActual.includes(normalizedExpected);
}

function rowMatchSemanticTarget(rowMatch: ResolvedRowMatch): Record<string, unknown> {
  if (rowMatch.type === 'position') {
    return { type: 'table-row', match_type: 'position', position: rowMatch.position };
  }
  if (rowMatch.type === 'legacy-row-text') {
    return { type: 'table-row', match_type: 'legacy-row-text', value: rowMatch.value };
  }
  return {
    type: 'table-row',
    match_type: rowMatch.type,
    conditions: rowMatch.conditions.map((condition) => ({ ...condition })),
  };
}

function rowMatchStrategy(rowMatch: ResolvedRowMatch): Record<string, unknown> {
  if (rowMatch.type === 'position') {
    return { type: 'position', position: rowMatch.position, exact: true, legacy: rowMatch.legacy };
  }
  if (rowMatch.type === 'legacy-row-text') {
    return { type: 'whole-row-text', operator: 'contains', value: rowMatch.value, exact: false, legacy: true };
  }
  return {
    type: rowMatch.type,
    columns: rowMatch.conditions.map((condition) => condition.column),
    conditions: rowMatch.conditions.map((condition) => ({ ...condition })),
    exact: rowMatch.conditions.every((condition) => condition.operator === 'equals'),
    legacy: rowMatch.legacy,
  };
}

function successMetadata(target: MatchedTableRow, rowMatch: ResolvedRowMatch): Record<string, unknown> {
  return {
    match: rowMatchStrategy(rowMatch),
    logical_candidate_count: 1,
    dom_clone_count: target.fixedRows.length,
    dom_candidate_count: 1 + target.fixedRows.length,
    logical_position: target.logicalPosition,
    row_key: target.rowKey || undefined,
    column_values: target.columnValues,
  };
}

function actionCandidates(scope: Locator, actionNames: string[], scopeName: string): LocatorCandidateSource[] {
  return actionNames.flatMap((name) => {
    const displayExactPattern = displayTextExactPattern(name);
    const exactText = scope.getByText(displayExactPattern);
    return [
      {
        locator: scope.getByRole('button', { name: displayExactPattern }),
        strategy: `button+display-exact-name:${name}`,
        preferredRole: 'button',
        exact: true,
        scope: scopeName,
        sourceId: 'table-row-action',
      },
      {
        locator: scope.getByRole('link', { name: displayExactPattern }),
        strategy: `link+display-exact-name:${name}`,
        preferredRole: 'button',
        exact: true,
        scope: scopeName,
        sourceId: 'table-row-action',
      },
      {
        locator: exactText.locator(
          'xpath=ancestor-or-self::*[self::button or self::a or @role="button" or @role="link"][1]',
        ),
        strategy: `exact-text-clickable-ancestor:${name}`,
        preferredRole: 'button',
        exact: true,
        scope: scopeName,
        sourceId: 'table-row-action',
      },
    ];
  });
}

async function scrollVisibleTableBodies(tables: TableDescriptor[]): Promise<boolean> {
  let scrolled = false;
  for (const table of tables) {
    const containers = table.root.locator(SCROLL_CONTAINER_SELECTOR);
    const containerCount = await containers.count().catch(() => 0);
    for (let containerIndex = 0; containerIndex < containerCount; containerIndex += 1) {
      const didScroll = await containers
        .nth(containerIndex)
        .evaluate((element) => {
          const target = element as HTMLElement;
          const before = target.scrollTop;
          const delta = Math.max(120, Math.floor(target.clientHeight * 0.8));
          target.scrollTop = Math.min(target.scrollTop + delta, target.scrollHeight);
          return target.scrollTop !== before;
        })
        .catch(() => false);
      scrolled = scrolled || didScroll;
    }
  }
  return scrolled;
}

function targetDescription(rowMatch: ResolvedRowMatch): string {
  if (rowMatch.type === 'position') {
    return `visible logical table row at position ${rowMatch.position}`;
  }
  if (rowMatch.type === 'legacy-row-text') {
    return `table row containing "${rowMatch.value}"`;
  }
  return rowMatch.conditions
    .map((condition) => `${condition.column} ${condition.operator} "${condition.value}"`)
    .join(' and ');
}

function resolvedActionNames(options: ClickTableRowActionOptions): string[] {
  const values = [
    ...(options.acceptedActionNames || []),
    ...(options.actionSemantic ? ACTION_ALIASES[options.actionSemantic] || [] : []),
    options.actionText || '',
  ];
  return [...new Set(values.map((value) => value.trim()).filter(Boolean))];
}

async function tableRowDiagnostic(target: MatchedTableRow, rowMatch: ResolvedRowMatch) {
  const text = displayText(await target.row.innerText().catch(() => ''));
  const strategy = rowMatchStrategy(rowMatch);
  return {
    text,
    accessibleName: text,
    role: 'row',
    visible: true,
    enabled: true,
    exact: strategy.exact === true,
    scope: 'visible-table',
    strategy: JSON.stringify(strategy),
    domPath: `table:${target.table.tableIndex + 1}/logical-row:${target.logicalPosition}/dom-row:${target.domRowIndex + 1}`,
    score: 110,
    columnValues: target.columnValues,
    domCloneCount: target.fixedRows.length,
  };
}

function displayText(value: string): string {
  return value.replace(/\s+/g, ' ').trim();
}

function normalizeText(value: string): string {
  return value.replace(/\s+/g, '').trim();
}

async function clickWithOverlayRetry(page: Page, target: Locator, timeout: number): Promise<void> {
  await dismissObstructiveOverlays(page);
  const firstAttemptTimeout = Math.min(timeout, 3000);
  const retryTimeout = Math.min(timeout, 10000);
  try {
    await target.click({ timeout: firstAttemptTimeout });
  } catch {
    await dismissObstructiveOverlays(page);
    await target.click({ timeout: retryTimeout });
  }
}

function wait(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

async function findActionCell(table: TableDescriptor, row: Locator, columnHint: string): Promise<Locator | null> {
  const cells = directCells(row);
  const cellCount = await cells.count();
  if (cellCount === 0) {
    throw new Error('Target table row has no visible cells.');
  }

  const headerIndex = findHeaderIndex(table.headers, columnHint);
  if (headerIndex >= 0 && headerIndex < cellCount) {
    const byHeader = cells.nth(headerIndex);
    await expect(byHeader, `action cell under "${columnHint}"`).toBeVisible();
    return byHeader;
  }

  return null;
}

function findHeaderIndex(headers: string[], columnHint: string): number {
  const resolved = resolveColumnIndexes(headers, [columnHint]);
  return resolved.missing.length ? -1 : resolved.byColumn.get(normalizeText(columnHint)) ?? -1;
}
