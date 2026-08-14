import type { Page } from '@playwright/test';

type WarningPattern = {
  label: string;
  pattern: RegExp;
};

const DEFAULT_WARNING_PATTERNS: WarningPattern[] = [
  { label: '加载失败', pattern: /加载失败/i },
  { label: '服务异常', pattern: /服务异常/i },
  { label: '请求失败', pattern: /请求失败/i },
  { label: '网络异常', pattern: /网络异常/i },
  { label: '系统异常', pattern: /系统异常/i },
  { label: '接口异常', pattern: /接口异常/i },
  { label: '页面异常', pattern: /页面异常/i },
  { label: '操作失败', pattern: /操作失败/i },
  { label: '服务暂不可用', pattern: /服务暂(?:时)?不可用/i },
  { label: '502 Bad Gateway', pattern: /502\s+Bad\s+Gateway/i },
  { label: '503 Service Unavailable', pattern: /503\s+Service\s+Unavailable/i },
  { label: '504 Gateway Timeout', pattern: /504\s+Gateway\s+Timeout/i },
  { label: '500 Internal Server Error', pattern: /500\s+Internal\s+Server\s+Error/i },
  { label: '404 Not Found', pattern: /404\s+Not\s+Found/i },
];

export async function observePageWarnings(page: Page): Promise<string[]> {
  if (page.isClosed()) return [];
  const bodyText = await page.locator('body').innerText({ timeout: 2000 }).catch(() => '');
  if (!bodyText) return [];

  const state = globalThis as typeof globalThis & { __agentObservedPageWarnings?: Set<string> };
  const seen = state.__agentObservedPageWarnings ?? new Set<string>();
  state.__agentObservedPageWarnings = seen;
  const observed: string[] = [];
  const configured = (process.env.AGENT_PAGE_WARNING_TEXTS || '')
    .split('|')
    .map((value) => value.trim())
    .filter(Boolean)
    .map((label): WarningPattern => ({ label, pattern: new RegExp(escapeRegExp(label), 'i') }));

  for (const candidate of [...DEFAULT_WARNING_PATTERNS, ...configured]) {
    if (!candidate.pattern.test(bodyText)) continue;
    const key = `${page.url()}|${candidate.label}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const message = `页面出现非阻断性提示“${candidate.label}”`;
    observed.push(message);
    console.warn(`[AGENT_PAGE_WARNING] ${JSON.stringify({ message, url: page.url() })}`);
  }
  return observed;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
