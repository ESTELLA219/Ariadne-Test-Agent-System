import type { Page, Response as PlaywrightResponse } from '@playwright/test';
import { throwStructuredFailure } from './diagnostics';
import { escapeRegExp } from './locator';

export type RunContext = {
  createdOrderNumber: string | null;
  networkEvidence: NetworkEvidence[];
  networkSequence: number;
  captureCursor: number;
  captureWindowStartSequence: number;
  captureWindowStartedAt: number;
  pendingEvidenceReads: Promise<void>[];
};

export type RunContextKey = keyof Pick<RunContext, 'createdOrderNumber'>;

type CaptureOrderNumberOptions = {
  label?: string;
  contextKey?: 'createdOrderNumber';
  pattern?: RegExp;
  sourceType?: 'network-response' | 'page-result' | 'table-delta' | 'receipt' | 'explicit-dom';
  sourceRef?: string;
  evidenceRef?: string;
};

type NetworkEvidence = {
  sequence: number;
  observedAt: number;
  values: string[];
  sourceRef: string;
  evidenceRef: string;
};

export function createRunContext(initial?: Partial<RunContext>): RunContext;
export function createRunContext(page?: Page, initial?: Partial<RunContext>): RunContext;
export function createRunContext(
  pageOrInitial?: Page | Partial<RunContext>,
  initial: Partial<RunContext> = {},
): RunContext {
  const page = isPageLike(pageOrInitial) ? pageOrInitial : undefined;
  const seed = page ? initial : ((pageOrInitial || {}) as Partial<RunContext>);
  const context: RunContext = {
    createdOrderNumber: normalizeContextValue(seed.createdOrderNumber),
    networkEvidence: [],
    networkSequence: 0,
    captureCursor: 0,
    captureWindowStartSequence: 0,
    captureWindowStartedAt: 0,
    pendingEvidenceReads: [],
  };
  if (page) installNetworkEvidenceObserver(page, context);
  return context;
}

export function beginRunContextEvidenceWindow(context: RunContext): void {
  context.captureWindowStartSequence = context.networkSequence;
  context.captureWindowStartedAt = Date.now();
}

export function setRunContextValue(
  context: RunContext,
  key: RunContextKey,
  value: string,
): string {
  const normalized = normalizeContextValue(value);
  if (!normalized) {
    throwStructuredFailure({
      failure_type: 'BUSINESS_CONTEXT_MISSING',
      failure_stage: 'set_run_context',
      message: `Run Context value "${key}" cannot be empty.`,
      semantic_target: { type: 'business-context', name: key },
      run_context: snapshotRunContext(context),
      recommended_repair: 'capture_stable_business_identifier',
    });
  }
  context[key] = normalized;
  return normalized;
}

export function requireRunContextValue(context: RunContext, key: string): string {
  if (!(key in context)) {
    throwStructuredFailure({
      failure_type: 'BUSINESS_CONTEXT_MISSING',
      failure_stage: 'read_run_context',
      message: `Run Context key "${key}" is not supported.`,
      semantic_target: { type: 'business-context', name: key },
      run_context: snapshotRunContext(context),
      recommended_repair: 'use_supported_context_key',
    });
  }
  const value = context[key as RunContextKey];
  if (!value) {
    throwStructuredFailure({
      failure_type: 'BUSINESS_CONTEXT_MISSING',
      failure_stage: 'read_run_context',
      message: `Run Context value "${key}" was used before it was captured.`,
      semantic_target: { type: 'business-context', name: key },
      run_context: snapshotRunContext(context),
      recommended_repair: 'capture_order_number_before_lookup',
    });
  }
  return value;
}

export async function captureOrderNumber(
  page: Page,
  context: RunContext,
  options: CaptureOrderNumberOptions = {},
): Promise<string> {
  const label = options.label?.trim() || '订单号';
  const contextKey = options.contextKey || 'createdOrderNumber';
  await flushNetworkEvidence(page, context);
  const runtimeNetworkContract =
    options.sourceType === 'network-response' &&
    (options.sourceRef || '').startsWith('runtime-observed:');
  if (runtimeNetworkContract) {
    return captureFromCurrentRunResponse(page, context, options, label, contextKey);
  }
  const bodyText = await page.locator('body').innerText().catch(() => '');
  const pattern = options.pattern || defaultOrderNumberPattern(label);
  const values = uniqueMatches(bodyText, pattern);

  if (values.length === 0) {
    throwStructuredFailure({
      failure_type: 'BUSINESS_CONTEXT_MISSING',
      failure_stage: 'capture_order_number',
      message: `Could not capture an order number next to "${label}".`,
      semantic_target: { type: 'business-context', name: contextKey, label },
      original_strategy: contextProducerStrategy(options),
      current_url: page.url(),
      run_context: snapshotRunContext(context),
      recommended_repair: 'add_stable_order_number_source_or_postcondition',
    });
  }
  if (values.length > 1) {
    throwStructuredFailure({
      failure_type: 'LOCATOR_AMBIGUOUS',
      failure_stage: 'capture_order_number',
      message: `Multiple order numbers matched "${label}"; refusing to choose by DOM order.`,
      semantic_target: { type: 'business-context', name: contextKey, label },
      original_strategy: contextProducerStrategy(options),
      candidate_count: values.length,
      visible_count: values.length,
      candidates: values.map((value) => ({
        text: value,
        accessibleName: value,
        role: null,
        visible: true,
        enabled: true,
        exact: true,
        scope: 'page-text',
        strategy: 'label-pattern',
        score: 95,
      })),
      current_url: page.url(),
      run_context: snapshotRunContext(context),
      recommended_repair: 'scope_order_number_capture_to_creation_result',
    });
  }

  return setRunContextValue(context, contextKey, values[0]);
}

async function captureFromCurrentRunResponse(
  page: Page,
  context: RunContext,
  options: CaptureOrderNumberOptions,
  label: string,
  contextKey: 'createdOrderNumber',
): Promise<string> {
  const evidence = currentRunNetworkEvidence(context);
  if (evidence.length === 0) {
    throwStructuredFailure({
      failure_type: 'BUSINESS_CONTEXT_MISSING',
      failure_stage: 'capture_order_number',
      message: `No unique current-run response field was observed for "${label}".`,
      semantic_target: { type: 'business-context', name: contextKey, label },
      original_strategy: contextProducerStrategy(options),
      current_url: page.url(),
      run_context: snapshotRunContext(context),
      recommended_repair: 'capture_stable_order_number_source_or_postcondition',
    });
  }
  const values = uniqueValues(evidence.flatMap((item) => item.values));
  if (values.length > 1) {
    const sourceRef = evidence.map((item) => item.sourceRef).join('; ');
    const evidenceRef = evidence.map((item) => item.evidenceRef).join('; ');
    throwStructuredFailure({
      failure_type: 'LOCATOR_AMBIGUOUS',
      failure_stage: 'capture_order_number',
      message: `Multiple current-run order identifiers were observed across ${sourceRef}; refusing to guess.`,
      semantic_target: { type: 'business-context', name: contextKey, label },
      original_strategy: contextProducerStrategy(options),
      observed_evidence: {
        sourceType: 'network-response',
        sourceRef,
        evidenceRef,
      },
      candidate_count: values.length,
      candidates: values.map((value) => ({
        text: value,
        accessibleName: value,
        role: null,
        visible: true,
        enabled: true,
        exact: true,
        scope: 'network-response',
        strategy: 'runtime-current-run-response',
        score: 100,
      })),
      current_url: page.url(),
      run_context: snapshotRunContext(context),
      recommended_repair: 'scope_order_number_capture_to_creation_response',
    });
  }
  context.captureCursor = context.networkSequence;
  return setRunContextValue(context, contextKey, values[0]);
}

export function snapshotRunContext(context: RunContext): Record<string, string | null> {
  return { createdOrderNumber: context.createdOrderNumber };
}

function installNetworkEvidenceObserver(page: Page, context: RunContext): void {
  page.context().on('response', (response) => {
    const request = response.request();
    const status = response.status();
    if (status < 200 || status >= 400 || !/^(POST|PUT|PATCH|DELETE)$/i.test(request.method())) return;
    if (/analytics|telemetry|beacon|metrics|countly|stats|track|tracking|log/i.test(response.url())) return;
    const sequence = ++context.networkSequence;
    const pending = readNetworkEvidence(response, request.method(), sequence, context)
      .catch(() => {
        // A non-JSON or already-consumed response is not evidence.  The
        // capture contract remains fail-closed and will report no evidence.
      })
      .finally(() => {
        const index = context.pendingEvidenceReads.indexOf(pending);
        if (index >= 0) context.pendingEvidenceReads.splice(index, 1);
      });
    context.pendingEvidenceReads.push(pending);
  });
}

async function flushNetworkEvidence(page: Page, context: RunContext): Promise<void> {
  await page.waitForLoadState('networkidle', { timeout: 1500 }).catch(() => undefined);
  if (context.pendingEvidenceReads.length > 0) await Promise.allSettled([...context.pendingEvidenceReads]);
}

async function readNetworkEvidence(
  response: PlaywrightResponse,
  method: string,
  sequence: number,
  context: RunContext,
): Promise<void> {
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    return;
  }
  const found: Array<{ value: string; path: string; score: number }> = [];
  collectOrderValues(payload, '$', response.url(), found);
  const maxScore = Math.max(...found.map((item) => item.score), 0);
  const values = uniqueValues(found.filter((item) => item.score === maxScore).map((item) => item.value));
  if (values.length === 0) return;
  const firstPath = found.find((item) => item.score === maxScore && values.includes(item.value))?.path || '$';
  context.networkEvidence.push({
    sequence,
    observedAt: Date.now(),
    values,
    sourceRef: `${method.toUpperCase()} ${safeResponsePath(response.url())}`,
    evidenceRef: `response body field ${firstPath}`,
  });
}

function collectOrderValues(
  value: unknown,
  path: string,
  responseUrl: string,
  output: Array<{ value: string; path: string; score: number }>,
  depth = 0,
): void {
  if (depth > 6 || value === null || value === undefined) return;
  if (Array.isArray(value)) {
    value.forEach((child, index) => collectOrderValues(child, `${path}[${index}]`, responseUrl, output, depth + 1));
    return;
  }
  if (typeof value !== 'object') return;
  for (const [key, child] of Object.entries(value as Record<string, unknown>)) {
    const childPath = `${path}.${key}`;
    const normalizedKey = key.replace(/[\s_-]/g, '').toLowerCase();
    const score = businessIdentifierScore(normalizedKey, responseUrl, path);
    if (score > 0 && isBusinessIdentifier(child)) {
      output.push({ value: String(child).trim(), path: childPath, score });
      continue;
    }
    collectOrderValues(child, childPath, responseUrl, output, depth + 1);
  }
}

function isBusinessIdentifier(value: unknown): boolean {
  if (typeof value !== 'string' && typeof value !== 'number') return false;
  const normalized = normalizeContextValue(String(value ?? '')) || '';
  return /^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$/.test(normalized);
}

function businessIdentifierScore(key: string, responseUrl: string, parentPath: string): number {
  if (
    /^(?:status|state|message|code|error|success|page|size|count|total|timestamp|createdat|updatedat|userid|tenantid|roleid|permissionid)$/.test(
      key,
    )
  ) {
    // `code` is a useful business key only when it is nested under an object
    // payload; protocol/status metadata should never become a run object.
    if (key !== 'code') return 0;
  }
  const objectPayload = /(?:^|\.)data(?:\.|$)|(?:^|\.)result(?:\.|$)|(?:^|\.)item(?:\.|$)/.test(parentPath);
  if (key === 'code' && !objectPayload) return 0;
  const domainKey = /(?:order|ticket|booking|reservation|record|entity|object|request|reference|identifier)/.test(key);
  if (domainKey) return 100;
  if (/(?:uuid|number|no|code|key|ref)$/.test(key)) return 80;
  if (/(?:^|[a-z])id$/.test(key)) {
    // Generic ids are accepted as a last-resort stable identifier, but only
    // from a mutation response's data/object payload, not arbitrary metadata.
    const mutationUrl = /\/(?:api\/)?[a-z0-9_-]+(?:\/|$)/i.test(safeResponsePath(responseUrl));
    return objectPayload && mutationUrl ? 50 : 0;
  }
  return 0;
}

function currentRunNetworkEvidence(context: RunContext): NetworkEvidence[] {
  const startSequence = Math.max(context.captureCursor, context.captureWindowStartSequence);
  const startTime = context.captureWindowStartedAt;
  return context.networkEvidence.filter(
    (item) => item.sequence > startSequence && (!startTime || item.observedAt >= startTime),
  );
}

function uniqueValues(values: string[]): string[] {
  return [...new Set(values.map((value) => normalizeContextValue(value)).filter((value): value is string => Boolean(value)))];
}

function safeResponsePath(value: string): string {
  try {
    const parsed = new URL(value);
    return `${parsed.origin}${parsed.pathname}`;
  } catch {
    return value.split(/[?#]/, 1)[0];
  }
}

function defaultOrderNumberPattern(label: string): RegExp {
  return new RegExp(`${escapeRegExp(label)}\\s*(?:[:：#]|为|是)?\\s*([A-Za-z0-9][A-Za-z0-9_-]{3,})`, 'gi');
}

function contextProducerStrategy(options: CaptureOrderNumberOptions): Record<string, string> {
  return {
    sourceType: options.sourceType || '',
    sourceRef: options.sourceRef || '',
    evidenceRef: options.evidenceRef || '',
  };
}

function uniqueMatches(text: string, pattern: RegExp): string[] {
  const flags = pattern.flags.includes('g') ? pattern.flags : `${pattern.flags}g`;
  const matcher = new RegExp(pattern.source, flags);
  const values: string[] = [];
  let match: RegExpExecArray | null;
  while ((match = matcher.exec(text)) !== null) {
    const value = normalizeContextValue(match[1] || match[0]);
    if (value && !values.includes(value)) {
      values.push(value);
    }
    if (match[0] === '') {
      matcher.lastIndex += 1;
    }
  }
  return values;
}

function normalizeContextValue(value: string | null | undefined): string | null {
  const normalized = (value || '').replace(/\s+/g, ' ').trim();
  return normalized || null;
}

function isPageLike(value: Page | Partial<RunContext> | undefined): value is Page {
  return Boolean(value && typeof (value as Page).context === 'function');
}
