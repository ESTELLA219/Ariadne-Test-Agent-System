export const STRUCTURED_FAILURE_PREFIX = 'AGENT_RUNNER_DIAGNOSTIC:';

export type RunnerFailureType =
  | 'LOCATOR_NOT_FOUND'
  | 'LOCATOR_HIDDEN'
  | 'LOCATOR_AMBIGUOUS'
  | 'LOCATOR_WRONG_CANDIDATE'
  | 'TEXT_ALIAS_MISMATCH'
  | 'TABLE_ROW_NOT_FOUND'
  | 'TABLE_COLUMN_NOT_FOUND'
  | 'BUSINESS_CONTEXT_MISSING'
  | 'POSTCONDITION_FAILED'
  | 'NAVIGATION_NOT_COMPLETED'
  | 'NEW_PAGE_NOT_CAPTURED'
  | 'OVERLAY_BLOCKING'
  | 'AUTH_STATE_EXPIRED'
  | 'AUTH_STATE_NOT_READY'
  | 'PORTAL_SELECTION_REQUIRED'
  | 'PRECONDITION_NOT_MET'
  | 'ELEMENT_DISABLED'
  | 'STALE_ELEMENT';

export type LocatorCandidateDiagnostic = {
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

export type RunnerFailureDiagnostic = {
  failure_type: RunnerFailureType;
  failure_stage: string;
  message: string;
  semantic_target?: Record<string, unknown>;
  original_strategy?: Record<string, unknown>;
  candidate_count?: number;
  logical_candidate_count?: number;
  dom_clone_count?: number;
  dom_candidate_count?: number;
  visible_count?: number;
  selected_candidate?: LocatorCandidateDiagnostic | null;
  best_candidate?: LocatorCandidateDiagnostic | null;
  candidates?: LocatorCandidateDiagnostic[];
  recommended_repair?: string;
  current_url?: string;
  page_title?: string;
  run_context?: Record<string, string | null>;
};

export class StructuredRunnerError extends Error {
  readonly diagnostic: RunnerFailureDiagnostic;

  constructor(diagnostic: RunnerFailureDiagnostic) {
    super(`${STRUCTURED_FAILURE_PREFIX}${JSON.stringify(diagnostic)}`);
    this.name = 'StructuredRunnerError';
    this.diagnostic = diagnostic;
  }
}

export function throwStructuredFailure(diagnostic: RunnerFailureDiagnostic): never {
  throw new StructuredRunnerError(diagnostic);
}
