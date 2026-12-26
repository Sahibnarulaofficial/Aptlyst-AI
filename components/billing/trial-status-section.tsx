'use client';

import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Lock,
  RefreshCw,
} from 'lucide-react';
import {
  deriveTrialViewKind,
  formatRemainingDuration,
} from '@/lib/billing-format';
import type { BillingTrialOut } from '@/lib/types';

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

interface TrialStatusSectionProps {
  trial: BillingTrialOut | null;
  isLoading: boolean;
  error: string | null;
  onRetry: () => void;
}

export function TrialStatusSection({
  trial,
  isLoading,
  error,
  onRetry,
}: TrialStatusSectionProps) {
  const kind = deriveTrialViewKind(trial, isLoading, error);

  if (kind === 'hidden') {
    return null;
  }

  if (kind === 'loading') {
    return (
      <div
        className="bg-slate-950 border border-slate-800 rounded-xl p-4 animate-pulse flex items-center justify-between gap-4"
        aria-busy="true"
        aria-label="Loading trial status"
      >
        <div className="space-y-2 flex-1">
          <div className="h-4 w-36 bg-slate-800 rounded" />
          <div className="h-3 w-72 max-w-full bg-slate-800 rounded" />
        </div>
        <div className="h-6 w-24 bg-slate-800 rounded-full shrink-0" />
      </div>
    );
  }

  if (kind === 'error') {
    return (
      <div className="bg-slate-950 border border-slate-800 rounded-xl p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-sm">
        <div className="flex items-start gap-3">
          <AlertCircle className="h-5 w-5 text-amber-400 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold text-slate-200">Unable to load trial status</p>
            <p className="text-slate-400 text-xs mt-0.5">{error}</p>
          </div>
        </div>
        <button
          type="button"
          onClick={onRetry}
          className="inline-flex items-center justify-center gap-1.5 border border-slate-700 hover:bg-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 text-slate-200 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors shrink-0"
          aria-label="Retry loading trial status"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Retry
        </button>
      </div>
    );
  }

  if (kind === 'superseded_by_paid') {
    return (
      <section
        aria-label="Trial status"
        className="bg-emerald-500/10 border border-emerald-500/20 rounded-xl p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-sm"
      >
        <div className="flex items-start gap-3">
          <CheckCircle2 className="h-5 w-5 text-emerald-400 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold text-emerald-200">Paid Subscription Active</p>
            <p className="text-emerald-300/90 text-xs mt-0.5">
              Your active paid subscription supersedes any prior free trial. Dashboard access and AI services are governed by your paid plan.
            </p>
          </div>
        </div>
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/25 shrink-0 self-start sm:self-center">
          Superseded by Paid
        </span>
      </section>
    );
  }

  if (kind === 'expired' && trial) {
    return (
      <section
        aria-label="Trial status"
        className="bg-rose-500/10 border border-rose-500/25 rounded-xl p-4 space-y-3 text-sm"
      >
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
          <div className="flex items-start gap-3">
            <Lock className="h-5 w-5 text-rose-400 shrink-0 mt-0.5" />
            <div>
              <h2 className="font-semibold text-rose-200">Free Trial Expired — AI Access Paused</h2>
              <p className="text-rose-300/90 text-xs mt-0.5">
                Your {trial.duration_days}-day free trial ended on {formatDate(trial.trial_ends_at)}. AI services are paused and the dashboard is in read-only mode. Trials do not automatically convert into paid plans.
              </p>
            </div>
          </div>
          <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-rose-500/15 text-rose-300 border border-rose-500/30 shrink-0 self-start sm:self-center">
            Read-Only
          </span>
        </div>

        <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-rose-200/80 pl-8">
          {trial.trial_started_at && (
            <span>Started: {formatDate(trial.trial_started_at)}</span>
          )}
          {trial.trial_ends_at && (
            <span>Ended: {formatDate(trial.trial_ends_at)}</span>
          )}
          <span>AI services: {trial.ai_available ? 'Available' : 'Paused'}</span>
          <span>Dashboard access: {trial.is_read_only ? 'Read-only' : 'Full access'}</span>
        </div>
      </section>
    );
  }

  // Active trial
  if (!trial) return null;
  return (
    <section
      aria-label="Trial status"
      className="bg-amber-500/10 border border-amber-500/20 rounded-xl p-4 space-y-3 text-sm"
    >
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
        <div className="flex items-start gap-3">
          <Clock className="h-5 w-5 text-amber-400 shrink-0 mt-0.5" />
          <div>
            <h2 className="font-semibold text-amber-200">
              Free Trial Active — {formatRemainingDuration(trial.remaining_seconds)}
            </h2>
            <p className="text-amber-300/90 text-xs mt-0.5">
              You are currently in your {trial.duration_days}-day free trial. Trials do not automatically convert into paid plans when they end.
            </p>
          </div>
        </div>
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-amber-500/15 text-amber-300 border border-amber-500/30 shrink-0 self-start sm:self-center">
          Trial Active
        </span>
      </div>

      <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-amber-200/80 pl-8">
        {trial.trial_started_at && (
          <span>Started: {formatDate(trial.trial_started_at)}</span>
        )}
        {trial.trial_ends_at && (
          <span>Expires: {formatDate(trial.trial_ends_at)}</span>
        )}
        <span>AI services: {trial.ai_available ? 'Available' : 'Paused'}</span>
        <span>Dashboard access: {trial.is_read_only ? 'Read-only' : 'Full access'}</span>
      </div>
    </section>
  );
}
