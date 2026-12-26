'use client';

import {
  AlertCircle,
  AlertTriangle,
  Layers,
  MessageSquare,
  RefreshCw,
} from 'lucide-react';
import { deriveSessionsViewKind } from '@/lib/billing-format';
import type { BillingSessionsOut } from '@/lib/types';

function formatDate(isoString?: string | null): string {
  if (!isoString) return '—';
  try {
    const date = new Date(isoString);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    });
  } catch {
    return '—';
  }
}

interface SessionsBalanceSectionProps {
  sessions: BillingSessionsOut | null;
  isLoading: boolean;
  error: string | null;
  onRetry: () => void;
}

export function SessionsBalanceSection({
  sessions,
  isLoading,
  error,
  onRetry,
}: SessionsBalanceSectionProps) {
  const kind = deriveSessionsViewKind(sessions, isLoading, error);

  return (
    <section
      aria-labelledby="conversation-sessions-heading"
      className="bg-slate-950 border border-slate-800 rounded-xl p-6 space-y-5"
    >
      <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <MessageSquare className="h-5 w-5 text-emerald-400 shrink-0" />
            <h2
              id="conversation-sessions-heading"
              className="text-lg font-bold tracking-tight text-slate-100"
            >
              Conversation Sessions
            </h2>
          </div>
          <p className="text-xs text-slate-400">
            Usage metering for visitor conversations. Tracked separately from Aptlyst Credits.
          </p>
        </div>

        <button
          type="button"
          onClick={onRetry}
          disabled={isLoading}
          className="inline-flex items-center justify-center gap-1.5 border border-slate-700 hover:bg-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 text-slate-200 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed shrink-0 self-start"
          aria-label="Refresh conversation session balances"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          Refresh
        </button>
      </div>

      {kind === 'loading' ? (
        <div className="space-y-4 animate-pulse" aria-busy="true" aria-label="Loading conversation sessions">
          <div className="h-10 w-44 bg-slate-800 rounded" />
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="h-32 bg-slate-900 rounded-lg border border-slate-800" />
            <div className="h-32 bg-slate-900 rounded-lg border border-slate-800" />
          </div>
        </div>
      ) : kind === 'error' ? (
        <div className="bg-slate-900/50 border border-slate-800 rounded-lg p-6 text-center space-y-3">
          <AlertCircle className="h-7 w-7 text-rose-400 mx-auto" />
          <div className="space-y-1">
            <p className="text-sm font-semibold text-slate-200">
              Unable to Load Conversation Sessions
            </p>
            <p className="text-xs text-slate-400 max-w-md mx-auto">{error}</p>
          </div>
          <button
            type="button"
            onClick={onRetry}
            className="inline-flex items-center gap-1.5 bg-slate-800 hover:bg-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 text-slate-200 px-3.5 py-1.5 rounded-lg text-xs font-medium transition-colors"
            aria-label="Retry loading conversation sessions"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Retry
          </button>
        </div>
      ) : kind === 'unprovisioned' ? (
        <div className="bg-slate-900/50 border border-slate-800 rounded-lg p-6 text-center space-y-2">
          <Layers className="h-7 w-7 text-slate-500 mx-auto" />
          <p className="text-sm font-semibold text-slate-200">
            No Session Allowance Provisioned
          </p>
          <p className="text-xs text-slate-400 max-w-md mx-auto">
            No monthly conversation session allowance or prepaid session pack is currently provisioned for this organization.
          </p>
        </div>
      ) : sessions ? (
        <div className="space-y-5">
          {kind === 'inactive_preserved' && (
            <div className="bg-amber-500/10 border border-amber-500/20 rounded-lg p-3.5 flex items-start gap-2.5 text-xs text-amber-200">
              <AlertTriangle className="h-4 w-4 text-amber-400 shrink-0 mt-0.5" />
              <p>
                Your subscription is currently inactive. Any unused prepaid session packs are preserved, but they are unavailable for use until an active subscription is restored.
              </p>
            </div>
          )}

          {/* Authoritative Session Totals */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 pb-4 border-b border-slate-800/80">
            <div>
              <span className="text-xs text-slate-400 block">
                {sessions.usable_now ? 'Total Usable Sessions' : 'Preserved Sessions'}
              </span>
              <span className="text-2xl font-bold text-slate-100 tabular-nums">
                {sessions.total_remaining.toLocaleString()}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Included Remaining</span>
              <span className="text-lg font-semibold text-slate-200 tabular-nums">
                {sessions.included_allowance_provisioned
                  ? sessions.included_remaining.toLocaleString()
                  : 'Unprovisioned'}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Prepaid Remaining</span>
              <span className="text-lg font-semibold text-slate-200 tabular-nums">
                {sessions.prepaid_remaining.toLocaleString()}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Eligibility</span>
              <span
                className={`text-sm font-semibold ${
                  sessions.usable_now ? 'text-emerald-400' : 'text-amber-400'
                }`}
              >
                {sessions.usable_now ? 'Eligible' : 'Inactive'}
              </span>
            </div>
          </div>

          {/* Separate Monthly Allowance & Prepaid Packs */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="bg-slate-900/50 border border-slate-800/80 rounded-lg p-4 space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <h4 className="text-sm font-semibold text-slate-200">
                    Monthly Included Allowance
                  </h4>
                  {sessions.period_end && (
                    <p className="text-xs text-slate-400 mt-0.5">
                      Current period ends {formatDate(sessions.period_end)}
                    </p>
                  )}
                </div>
                {sessions.included_allowance && (
                  <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 border border-slate-700 capitalize shrink-0">
                    {sessions.included_allowance.status}
                  </span>
                )}
              </div>

              {sessions.included_allowance_provisioned && sessions.included_allowance ? (
                <div className="grid grid-cols-3 gap-2 text-xs pt-2 border-t border-slate-800/80">
                  <div>
                    <span className="text-slate-400 block">Allowance</span>
                    <span className="text-sm font-medium text-slate-200 tabular-nums">
                      {sessions.included_allowance.granted_sessions.toLocaleString()}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-400 block">Consumed</span>
                    <span className="text-sm font-medium text-slate-200 tabular-nums">
                      {sessions.included_allowance.consumed_sessions.toLocaleString()}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-400 block">Remaining</span>
                    <span className="text-sm font-semibold text-slate-100 tabular-nums">
                      {sessions.included_allowance.remaining_sessions.toLocaleString()}
                    </span>
                  </div>
                </div>
              ) : (
                <p className="text-xs text-slate-400 pt-2 border-t border-slate-800/80">
                  Monthly included session allowance is not provisioned for this billing period.
                </p>
              )}
            </div>

            <div className="bg-slate-900/50 border border-slate-800/80 rounded-lg p-4 space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <h4 className="text-sm font-semibold text-slate-200">
                    Prepaid Session Packs
                  </h4>
                  <p className="text-xs text-slate-400 mt-0.5">
                    {sessions.active_pack_count} active pack{sessions.active_pack_count === 1 ? '' : 's'} (consumed oldest first)
                  </p>
                </div>
              </div>

              {sessions.prepaid_packs.length > 0 ? (
                <ul className="space-y-2 pt-2 border-t border-slate-800/80">
                  {sessions.prepaid_packs.map((pack) => (
                    <li
                      key={pack.id}
                      className="flex items-center justify-between gap-3 text-xs"
                    >
                      <div className="min-w-0">
                        <span className="text-slate-200 font-medium block truncate">
                          {pack.purchase_reference}
                        </span>
                        <span className="text-slate-400">
                          Purchased {formatDate(pack.purchased_at)}
                        </span>
                      </div>
                      <span className="text-slate-100 font-semibold tabular-nums shrink-0">
                        {pack.remaining_sessions.toLocaleString()} / {pack.granted_sessions.toLocaleString()} left
                      </span>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="text-xs text-slate-400 pt-2 border-t border-slate-800/80">
                  No active prepaid session packs.
                </p>
              )}
            </div>
          </div>
        </div>
      ) : null}

      {/* Concise Session Policy */}
      <ul className="pt-3 border-t border-slate-800/80 grid grid-cols-1 md:grid-cols-3 gap-2 text-xs text-slate-400 list-disc list-inside">
        <li>A session begins when a visitor sends their first message.</li>
        <li>A session expires after 30 minutes of visitor inactivity.</li>
        <li>Included sessions are consumed before prepaid packs.</li>
      </ul>
    </section>
  );
}
