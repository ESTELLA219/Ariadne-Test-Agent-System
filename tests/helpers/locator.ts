import type { Locator } from '@playwright/test';
import { throwStructuredFailure } from './diagnostics';

type RunnerFailureType =
  | 'LOCATOR_NOT_FOUND'
  | 'LOCATOR_HIDDEN'
  | 'LOCATOR_AMBIGUOUS'
  | 'ELEMENT_DISABLED';

type LocatorCandidateDiagnostic = {
  text: string;
  accessibleName?: string;
  role?: string | null;
  visible: boolean;
  enabled: boolean;
  exact: boolean;
  scope: string;
  strategy: string;
  domPath?: string;
  score: number;
};

type FirstVisibleOptions = {
  timeout?: number;
  interval?: number;
};

export type LocatorCandidateSource = {
  locator: Locator;
  strategy: string;
  scope: string;
  exact?: boolean;
  preferredRole?: string;
  sourceId?: string;
  testId?: boolean;
  matches?: (locator: Locator) => Promise<boolean>;
};

export type ResolveLocatorOptions = {
  timeout?: number;
  interval?: number;
  ambiguityScoreGap?: number;
  allowEquivalentCandidates?: boolean;
  failureStage: string;
  semanticTarget: Record<string, unknown>;
  currentUrl?: string;
  recommendedRepair?: string;
  runContext?: Record<string, string | null>;
};

type RankedLocatorCandidate = {
  locator: Locator;
  diagnostic: LocatorCandidateDiagnostic;
  dedupeKey: string;
};

export async function resolveLocator(
  sources: LocatorCandidateSource[],
  options: ResolveLocatorOptions,
): Promise<Locator> {
  const timeout = options.timeout ?? 30000;
  const interval = options.interval ?? 250;
  const ambiguityScoreGap = options.ambiguityScoreGap ?? 10;
  const deadline = Date.now() + timeout;
  let lastCandidates: RankedLocatorCandidate[] = [];

  while (Date.now() <= deadline) {
    lastCandidates = await collectCandidates(sources);
    const actionable = lastCandidates
      .filter((candidate) => candidate.diagnostic.visible && candidate.diagnostic.enabled)
      .sort((left, right) => right.diagnostic.score - left.diagnostic.score);

    if (actionable.length > 0) {
      const best = actionable[0];
      const second = actionable[1];
      if (
        second &&
        best.diagnostic.score - second.diagnostic.score <= ambiguityScoreGap &&
        !options.allowEquivalentCandidates
      ) {
        throwResolutionFailure('LOCATOR_AMBIGUOUS', options, lastCandidates, {
          message: 'Multiple visible candidates have equivalent semantic scores; refusing DOM-order selection.',
          bestCandidate: best.diagnostic,
          recommendedRepair: options.recommendedRepair || 'add_scope_role_exact_or_business_row',
        });
      }
      return best.locator;
    }
    await delay(interval);
  }

  const visible = lastCandidates.filter((candidate) => candidate.diagnostic.visible);
  const hidden = lastCandidates.filter((candidate) => !candidate.diagnostic.visible);
  const failureType: RunnerFailureType =
    visible.length > 0
      ? 'ELEMENT_DISABLED'
      : hidden.length > 0
        ? 'LOCATOR_HIDDEN'
        : 'LOCATOR_NOT_FOUND';
  const message =
    failureType === 'ELEMENT_DISABLED'
      ? 'Matching candidates are visible but disabled.'
      : failureType === 'LOCATOR_HIDDEN'
        ? 'Matching candidates exist but none are visible.'
        : 'No candidate matched the semantic target.';
  throwResolutionFailure(failureType, options, lastCandidates, {
    message,
    bestCandidate: lastCandidates.sort((left, right) => right.diagnostic.score - left.diagnostic.score)[0]
      ?.diagnostic,
    recommendedRepair:
      options.recommendedRepair ||
      (failureType === 'LOCATOR_HIDDEN'
        ? 'filter_hidden_and_add_scope'
        : failureType === 'ELEMENT_DISABLED'
          ? 'wait_for_enabled_business_state'
          : 'verify_target_name_role_and_scope'),
  });
}

export async function firstVisible(
  candidates: Locator[],
  description: string,
  options: FirstVisibleOptions = {},
): Promise<Locator> {
  const timeout = options.timeout ?? 30000;
  const interval = options.interval ?? 250;
  const deadline = Date.now() + timeout;

  while (Date.now() <= deadline) {
    for (const locator of candidates) {
      const count = await locator.count().catch(() => 0);
      for (let index = 0; index < count; index += 1) {
        const candidate = locator.nth(index);
        if (await candidate.isVisible().catch(() => false)) {
          return candidate;
        }
      }
    }
    await delay(interval);
  }

  throw new Error(`Could not find visible element within ${timeout}ms: ${description}`);
}

export function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

async function collectCandidates(sources: LocatorCandidateSource[]): Promise<RankedLocatorCandidate[]> {
  const byElement = new Map<string, RankedLocatorCandidate>();
  for (let sourceIndex = 0; sourceIndex < sources.length; sourceIndex += 1) {
    const source = sources[sourceIndex];
    const count = Math.min(await source.locator.count().catch(() => 0), 50);
    for (let index = 0; index < count; index += 1) {
      const locator = source.locator.nth(index);
      const matches = source.matches ? await source.matches(locator).catch(() => false) : true;
      if (!matches) {
        continue;
      }
      const visible = await locator.isVisible().catch(() => false);
      const enabled = await locator.isEnabled().catch(() => false);
      const element = await locator
        .evaluate((node) => {
          const element = node as HTMLElement;
          const tag = element.tagName.toLowerCase();
          const implicitRole =
            tag === 'button'
              ? 'button'
              : tag === 'a' && element.hasAttribute('href')
                ? 'link'
                : tag === 'input'
                  ? 'textbox'
                  : null;
          const segments: string[] = [];
          let current: Element | null = element;
          while (current && segments.length < 12) {
            const parent: Element | null = current.parentElement;
            const siblings = parent
              ? Array.from(parent.children).filter((item: Element) => item.tagName === current!.tagName)
              : [];
            const position = siblings.length > 1 ? `:nth-of-type(${siblings.indexOf(current) + 1})` : '';
            segments.unshift(`${current.tagName.toLowerCase()}${position}`);
            current = parent;
          }
          const text = (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
          return {
            text,
            accessibleName: (
              element.getAttribute('aria-label') ||
              element.getAttribute('title') ||
              text
            ).replace(/\s+/g, ' ').trim(),
            role: element.getAttribute('role') || implicitRole,
            domPath: segments.join(' > '),
          };
        })
        .catch(() => ({ text: '', accessibleName: '', role: null, domPath: '' }));
      const exact = source.exact ?? false;
      const roleMatches = Boolean(source.preferredRole && element.role === source.preferredRole);
      const score =
        (visible ? 50 : -100) +
        (enabled ? 15 : -50) +
        (exact ? 25 : 5) +
        (roleMatches ? 30 : 0) +
        (source.scope ? 20 : 0) +
        (source.testId ? 40 : 0);
      const diagnostic: LocatorCandidateDiagnostic = {
        text: element.text,
        accessibleName: element.accessibleName,
        role: element.role,
        visible,
        enabled,
        exact,
        scope: source.scope,
        strategy: source.strategy,
        domPath: element.domPath,
        score,
      };
      const dedupeKey = `${source.sourceId || sourceIndex}:${element.domPath || index}`;
      const candidate = { locator, diagnostic, dedupeKey };
      const previous = byElement.get(dedupeKey);
      if (!previous || previous.diagnostic.score < diagnostic.score) {
        byElement.set(dedupeKey, candidate);
      }
    }
  }
  return [...byElement.values()];
}

function throwResolutionFailure(
  failureType: RunnerFailureType,
  options: ResolveLocatorOptions,
  candidates: RankedLocatorCandidate[],
  details: {
    message: string;
    bestCandidate?: LocatorCandidateDiagnostic;
    recommendedRepair: string;
  },
): never {
  const diagnostics = candidates
    .map((candidate) => candidate.diagnostic)
    .sort((left, right) => right.score - left.score);
  throwStructuredFailure({
    failure_type: failureType,
    failure_stage: options.failureStage,
    message: details.message,
    semantic_target: options.semanticTarget,
    original_strategy: {
      candidate_strategies: [...new Set(diagnostics.map((candidate) => candidate.strategy))],
      selection: 'semantic-score-with-ambiguity-rejection',
    },
    candidate_count: diagnostics.length,
    visible_count: diagnostics.filter((candidate) => candidate.visible).length,
    selected_candidate: null,
    best_candidate: details.bestCandidate || null,
    candidates: diagnostics,
    recommended_repair: details.recommendedRepair,
    current_url: options.currentUrl,
    run_context: options.runContext,
  });
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
