import type {
  BillingCreditsOut,
  BillingSessionsOut,
  BillingTrialOut,
} from './types.ts';

/**
 * Pure formatting and view-state helpers for the F.6.2.1 billing dashboard.
 *
 * Guarantees:
 * - Zero floating-point arithmetic or silent rounding on Aptlyst Credit strings.
 * - Authoritative server-provided remaining time (never reads browser clock).
 * - Explicit distinction between loading, error, unconfigured, unprovisioned, and zero.
 */

const EXACT_DECIMAL_RE = /^(-?)(\d+)(?:\.(\d+))?$/;

/**
 * Format an exact fixed-scale decimal credit string with readable integer grouping.
 * Preserves every meaningful fractional digit and trims only trailing fractional zeros.
 * Never converts to IEEE-754 float or silently rounds.
 */
export function formatExactCredits(raw: string | null | undefined): string {
  if (typeof raw !== 'string') {
    return '—';
  }
  const trimmed = raw.trim();
  const match = EXACT_DECIMAL_RE.exec(trimmed);
  if (!match) {
    return '—';
  }
  const [, sign, intPartRaw, fracPartRaw] = match;
  const intNormalized = intPartRaw.replace(/^0+(?=\d)/, '');
  const intGrouped = intNormalized.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  const fracTrimmed = fracPartRaw ? fracPartRaw.replace(/0+$/, '') : '';
  const effectiveSign =
    sign === '-' && (intNormalized !== '0' || fracTrimmed.length > 0) ? '-' : '';
  return fracTrimmed.length > 0
    ? `${effectiveSign}${intGrouped}.${fracTrimmed}`
    : `${effectiveSign}${intGrouped}`;
}

/**
 * Format server-provided remaining trial seconds without consulting browser time.
 */
export function formatRemainingDuration(
  remainingSeconds: number | null | undefined,
): string {
  if (remainingSeconds === null || remainingSeconds === undefined || remainingSeconds < 0) {
    return '—';
  }
  const totalSeconds = Math.floor(remainingSeconds);
  if (totalSeconds === 0) {
    return 'Expired';
  }
  const days = Math.floor(totalSeconds / 86400);
  const hours = Math.floor((totalSeconds % 86400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);

  if (days > 0) {
    return hours > 0
      ? `${days}d ${hours}h remaining`
      : `${days}d remaining`;
  }
  if (hours > 0) {
    return minutes > 0
      ? `${hours}h ${minutes}m remaining`
      : `${hours}h remaining`;
  }
  return minutes > 0 ? `${minutes}m remaining` : 'Less than 1 minute remaining';
}

export type CreditsViewKind =
  | 'loading'
  | 'error'
  | 'unconfigured'
  | 'unprovisioned'
  | 'provisioned';

export function deriveCreditsViewKind(
  credits: BillingCreditsOut | null,
  isLoading: boolean,
  error: string | null,
): CreditsViewKind {
  if (isLoading) return 'loading';
  if (error) return 'error';
  if (!credits) return 'unprovisioned';
  if (!credits.ledger_configured) return 'unconfigured';
  if (!credits.provisioned || credits.status === 'unprovisioned') return 'unprovisioned';
  return 'provisioned';
}

export type SessionsViewKind =
  | 'loading'
  | 'error'
  | 'unprovisioned'
  | 'inactive_preserved'
  | 'usable';

export function deriveSessionsViewKind(
  sessions: BillingSessionsOut | null,
  isLoading: boolean,
  error: string | null,
): SessionsViewKind {
  if (isLoading) return 'loading';
  if (error) return 'error';
  if (!sessions || sessions.status === 'unprovisioned') return 'unprovisioned';
  if (sessions.status === 'inactive_preserved' || !sessions.usable_now) {
    return 'inactive_preserved';
  }
  return 'usable';
}

export type TrialViewKind =
  | 'loading'
  | 'error'
  | 'hidden'
  | 'active'
  | 'expired'
  | 'superseded_by_paid';

export function deriveTrialViewKind(
  trial: BillingTrialOut | null,
  isLoading: boolean,
  error: string | null,
): TrialViewKind {
  if (isLoading) return 'loading';
  if (error) return 'error';
  if (!trial || trial.status === 'not_started') return 'hidden';
  if (trial.paid_subscription_active || trial.status === 'superseded_by_paid') {
    return 'superseded_by_paid';
  }
  if (trial.status === 'expired') return 'expired';
  return 'active';
}

/**
 * Guard preventing responses for a previously selected organization from
 * overwriting the currently selected organization's dashboard state.
 */
export function isStaleOrgResponse(
  requestOrgId: string | null | undefined,
  currentOrgId: string | null | undefined,
): boolean {
  if (!requestOrgId || !currentOrgId) return true;
  return requestOrgId !== currentOrgId;
}
