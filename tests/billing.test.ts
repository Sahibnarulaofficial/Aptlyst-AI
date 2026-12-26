import { describe, it, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import {
  ApiError,
  getBillingCredits,
  getBillingSessions,
  getBillingTrial,
} from '../lib/api.ts';
import {
  deriveCreditsViewKind,
  deriveSessionsViewKind,
  deriveTrialViewKind,
  formatExactCredits,
  formatRemainingDuration,
  isStaleOrgResponse,
} from '../lib/billing-format.ts';
import type {
  BillingCreditsOut,
  BillingSessionsOut,
  BillingTrialOut,
} from '../lib/types.ts';

describe('Stage F.6.2.1 Billing API Clients (lib/api.ts)', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('calls GET /billing/credits with auth header and optional query params', async () => {
    let capturedUrl = '';
    let capturedMethod = '';
    let capturedAuth = '';

    const payload: BillingCreditsOut = {
      organization_id: 'org-1',
      billing_period_id: 'bp-1',
      status: 'provisioned',
      ledger_configured: true,
      provisioned: true,
      micro_credits_per_credit: 1_000_000,
      included: {
        account_id: 'acct-inc',
        pool_type: 'included',
        status: 'active',
        granted_micro_credits: 1_000_000_000,
        granted_credits: '1000.000000',
        consumed_micro_credits: 250_123_456,
        consumed_credits: '250.123456',
        reserved_micro_credits: 500_000,
        reserved_credits: '0.500000',
        expired_micro_credits: 0,
        expired_credits: '0.000000',
        absorbed_overrun_micro_credits: 0,
        absorbed_overrun_credits: '0.000000',
        available_micro_credits: 749_376_544,
        available_credits: '749.376544',
      },
      purchased: null,
      total_granted_micro_credits: 1_000_000_000,
      total_granted_credits: '1000.000000',
      total_consumed_micro_credits: 250_123_456,
      total_consumed_credits: '250.123456',
      total_reserved_micro_credits: 500_000,
      total_reserved_credits: '0.500000',
      total_expired_micro_credits: 0,
      total_expired_credits: '0.000000',
      total_available_micro_credits: 749_376_544,
      total_available_credits: '749.376544',
      byok_excluded: true,
      entries: [],
    };

    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      capturedUrl = String(input);
      capturedMethod = init?.method || '';
      capturedAuth = new Headers(init?.headers).get('Authorization') || '';
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const res = await getBillingCredits('org-1', {
      token: 'jwt-123',
      includeEntries: true,
      poolType: 'included',
      limit: 10,
      offset: 5,
    });

    assert.equal(capturedMethod, 'GET');
    assert.equal(capturedAuth, 'Bearer jwt-123');
    assert.equal(
      capturedUrl,
      'http://localhost:8000/api/v1/organizations/org-1/billing/credits?include_entries=true&pool_type=included&limit=10&offset=5',
    );
    assert.equal(res.included?.available_credits, '749.376544');
    assert.equal(res.purchased, null);
    assert.equal(res.byok_excluded, true);
  });

  it('calls GET /billing/sessions with encoded org id and Bearer token', async () => {
    let capturedUrl = '';
    let capturedAuth = '';

    const payload: BillingSessionsOut = {
      organization_id: 'org/special',
      status: 'usable',
      included_allowance_provisioned: true,
      included_allowance: {
        id: 'allow-1',
        billing_period_id: 'bp-1',
        granted_sessions: 100,
        consumed_sessions: 15,
        remaining_sessions: 85,
        status: 'active',
      },
      prepaid_packs: [
        {
          id: 'pack-1',
          purchase_reference: 'pack_old',
          granted_sessions: 50,
          consumed_sessions: 10,
          remaining_sessions: 40,
          status: 'active',
          purchased_at: '2026-12-01T00:00:00Z',
        },
      ],
      active_pack_count: 1,
      included_remaining: 85,
      prepaid_remaining: 40,
      total_remaining: 125,
      usable_now: true,
      consumption_order: 'included_first_then_prepaid_fifo',
      inactivity_preserves_prepaid_packs: true,
    };

    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      capturedUrl = String(input);
      capturedAuth = new Headers(init?.headers).get('Authorization') || '';
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const res = await getBillingSessions('org/special', 'jwt-abc');
    assert.equal(
      capturedUrl,
      'http://localhost:8000/api/v1/organizations/org%2Fspecial/billing/sessions',
    );
    assert.equal(capturedAuth, 'Bearer jwt-abc');
    assert.equal(res.total_remaining, 125);
    assert.equal(res.prepaid_packs[0].purchase_reference, 'pack_old');
  });

  it('calls GET /billing/trial and propagates ApiError on failure', async () => {
    globalThis.fetch = async () => {
      return new Response(JSON.stringify({ detail: 'Organization not found' }), {
        status: 404,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    await assert.rejects(
      async () => {
        await getBillingTrial('org-other', 'jwt-abc');
      },
      (err: unknown) => {
        assert(err instanceof ApiError);
        assert.equal(err.status, 404);
        assert.equal(err.message, 'Organization not found');
        return true;
      },
    );
  });
});

describe('Stage F.6.2.1 Billing Formatting & View-State Helpers', () => {
  it('formats exact decimal Aptlyst Credit strings without rounding or floats', () => {
    assert.equal(formatExactCredits('0.000000'), '0');
    assert.equal(formatExactCredits('1000.000000'), '1,000');
    assert.equal(formatExactCredits('749.376544'), '749.376544');
    assert.equal(formatExactCredits('0.000001'), '0.000001');
    assert.equal(formatExactCredits('1234567.123400'), '1,234,567.1234');
    assert.equal(formatExactCredits('-0.000500'), '-0.0005');
    assert.equal(formatExactCredits('-0.000000'), '0');
    assert.equal(formatExactCredits('invalid'), '—');
    assert.equal(formatExactCredits(null), '—');
  });

  it('formats server-provided remaining trial duration', () => {
    assert.equal(formatRemainingDuration(0), 'Expired');
    assert.equal(formatRemainingDuration(30), 'Less than 1 minute remaining');
    assert.equal(formatRemainingDuration(900), '15m remaining');
    assert.equal(formatRemainingDuration(2 * 3600 + 30 * 60), '2h 30m remaining');
    assert.equal(formatRemainingDuration(5 * 86400 + 4 * 3600), '5d 4h remaining');
    assert.equal(formatRemainingDuration(null), '—');
  });

  it('derives credits view states distinctly for loading, error, unconfigured, unprovisioned, and provisioned', () => {
    assert.equal(deriveCreditsViewKind(null, true, null), 'loading');
    assert.equal(deriveCreditsViewKind(null, false, 'Service unavailable'), 'error');

    const base: BillingCreditsOut = {
      organization_id: 'org-1',
      status: 'unprovisioned',
      ledger_configured: false,
      provisioned: false,
      micro_credits_per_credit: 1_000_000,
      total_granted_micro_credits: 0,
      total_granted_credits: '0.000000',
      total_consumed_micro_credits: 0,
      total_consumed_credits: '0.000000',
      total_reserved_micro_credits: 0,
      total_reserved_credits: '0.000000',
      total_expired_micro_credits: 0,
      total_expired_credits: '0.000000',
      total_available_micro_credits: 0,
      total_available_credits: '0.000000',
      byok_excluded: true,
      entries: [],
    };
    assert.equal(deriveCreditsViewKind(base, false, null), 'unconfigured');
    assert.equal(
      deriveCreditsViewKind({ ...base, ledger_configured: true }, false, null),
      'unprovisioned',
    );
    assert.equal(
      deriveCreditsViewKind(
        { ...base, ledger_configured: true, provisioned: true, status: 'provisioned' },
        false,
        null,
      ),
      'provisioned',
    );
  });

  it('derives sessions view states for unprovisioned, inactive preserved, and usable', () => {
    const base: BillingSessionsOut = {
      organization_id: 'org-1',
      status: 'unprovisioned',
      included_allowance_provisioned: false,
      prepaid_packs: [],
      active_pack_count: 0,
      included_remaining: 0,
      prepaid_remaining: 0,
      total_remaining: 0,
      usable_now: false,
      consumption_order: 'included_first_then_prepaid_fifo',
      inactivity_preserves_prepaid_packs: true,
    };
    assert.equal(deriveSessionsViewKind(null, true, null), 'loading');
    assert.equal(deriveSessionsViewKind(null, false, 'boom'), 'error');
    assert.equal(deriveSessionsViewKind(base, false, null), 'unprovisioned');
    assert.equal(
      deriveSessionsViewKind(
        { ...base, status: 'inactive_preserved', prepaid_remaining: 50, total_remaining: 50 },
        false,
        null,
      ),
      'inactive_preserved',
    );
    assert.equal(
      deriveSessionsViewKind(
        { ...base, status: 'usable', usable_now: true, included_remaining: 100, total_remaining: 100 },
        false,
        null,
      ),
      'usable',
    );
  });

  it('derives trial view states accurately without showing expired warning on paid override', () => {
    const base: BillingTrialOut = {
      organization_id: 'org-1',
      status: 'not_started',
      has_trial: false,
      server_time: '2026-12-26T00:00:00Z',
      remaining_seconds: null,
      duration_days: 7,
      can_read: true,
      can_mutate: false,
      is_read_only: true,
      ai_available: false,
      paid_subscription_active: false,
      trial_inference_provider: 'groq',
      reason: 'no_active_entitlement',
    };
    assert.equal(deriveTrialViewKind(base, false, null), 'hidden');
    assert.equal(
      deriveTrialViewKind({ ...base, status: 'active', has_trial: true, can_mutate: true, is_read_only: false, ai_available: true }, false, null),
      'active',
    );
    assert.equal(
      deriveTrialViewKind({ ...base, status: 'expired', has_trial: true }, false, null),
      'expired',
    );
    assert.equal(
      deriveTrialViewKind(
        { ...base, status: 'expired', has_trial: true, paid_subscription_active: true },
        false,
        null,
      ),
      'superseded_by_paid',
    );
  });

  it('guards against stale organization responses', () => {
    assert.equal(isStaleOrgResponse('org-1', 'org-1'), false);
    assert.equal(isStaleOrgResponse('org-1', 'org-2'), true);
    assert.equal(isStaleOrgResponse('org-1', undefined), true);
    assert.equal(isStaleOrgResponse(undefined, 'org-1'), true);
  });
});
