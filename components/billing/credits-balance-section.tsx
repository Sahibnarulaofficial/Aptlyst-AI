'use client';

import {
  AlertCircle,
  Coins,
  Layers,
  RefreshCw,
} from 'lucide-react';
import {
  deriveCreditsViewKind,
  formatExactCredits,
} from '@/lib/billing-format';
import type { BillingCreditsOut, CreditPoolBalanceOut } from '@/lib/types';

interface PoolCardProps {
  title: string;
  subtitle: string;
  pool: CreditPoolBalanceOut | null | undefined;
}

function PoolCard({ title, subtitle, pool }: PoolCardProps) {
  return (
    <div className="bg-slate-900/50 border border-slate-800/80 rounded-lg p-4 space-y-3">
      <div className="flex items-start justify-between gap-2">
        <div>
          <h4 className="text-sm font-semibold text-slate-200">{title}</h4>
          <p className="text-xs text-slate-400 mt-0.5">{subtitle}</p>
        </div>
        {pool && (
          <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 border border-slate-700 capitalize shrink-0">
            {pool.status}
          </span>
        )}
      </div>

      {pool ? (
        <div className="grid grid-cols-2 gap-3 text-xs pt-2 border-t border-slate-800/80">
          <div>
            <span className="text-slate-400 block">Available</span>
            <span className="text-sm font-semibold text-slate-100 tabular-nums">
              {formatExactCredits(pool.available_credits)}
            </span>
          </div>
          <div>
            <span className="text-slate-400 block">Granted</span>
            <span className="text-sm font-medium text-slate-200 tabular-nums">
              {formatExactCredits(pool.granted_credits)}
            </span>
          </div>
          <div>
            <span className="text-slate-400 block">Consumed</span>
            <span className="text-sm font-medium text-slate-200 tabular-nums">
              {formatExactCredits(pool.consumed_credits)}
            </span>
          </div>
          <div>
            <span className="text-slate-400 block">Reserved</span>
            <span className="text-sm font-medium text-slate-200 tabular-nums">
              {formatExactCredits(pool.reserved_credits)}
            </span>
          </div>
          <div>
            <span className="text-slate-400 block">Expired</span>
            <span className="text-sm font-medium text-slate-200 tabular-nums">
              {formatExactCredits(pool.expired_credits)}
            </span>
          </div>
        </div>
      ) : (
        <p className="text-xs text-slate-400 pt-2 border-t border-slate-800/80">
          Not provisioned for this billing period.
        </p>
      )}
    </div>
  );
}

interface CreditsBalanceSectionProps {
  credits: BillingCreditsOut | null;
  isLoading: boolean;
  error: string | null;
  onRetry: () => void;
}

export function CreditsBalanceSection({
  credits,
  isLoading,
  error,
  onRetry,
}: CreditsBalanceSectionProps) {
  const kind = deriveCreditsViewKind(credits, isLoading, error);

  return (
    <section
      aria-labelledby="aptlyst-credits-heading"
      className="bg-slate-950 border border-slate-800 rounded-xl p-6 space-y-5"
    >
      <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Coins className="h-5 w-5 text-blue-400 shrink-0" />
            <h2
              id="aptlyst-credits-heading"
              className="text-lg font-bold tracking-tight text-slate-100"
            >
              Aptlyst Credits
            </h2>
          </div>
          <p className="text-xs text-slate-400">
            Managed AI usage balance. Separate from conversation session allowances and BYOK provider usage.
          </p>
        </div>

        <button
          type="button"
          onClick={onRetry}
          disabled={isLoading}
          className="inline-flex items-center justify-center gap-1.5 border border-slate-700 hover:bg-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 text-slate-200 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed shrink-0 self-start"
          aria-label="Refresh Aptlyst Credits balance"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          Refresh
        </button>
      </div>

      {kind === 'loading' ? (
        <div className="space-y-4 animate-pulse" aria-busy="true" aria-label="Loading Aptlyst Credits">
          <div className="h-10 w-48 bg-slate-800 rounded" />
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="h-36 bg-slate-900 rounded-lg border border-slate-800" />
            <div className="h-36 bg-slate-900 rounded-lg border border-slate-800" />
          </div>
        </div>
      ) : kind === 'error' ? (
        <div className="bg-slate-900/50 border border-slate-800 rounded-lg p-6 text-center space-y-3">
          <AlertCircle className="h-7 w-7 text-rose-400 mx-auto" />
          <div className="space-y-1">
            <p className="text-sm font-semibold text-slate-200">
              Aptlyst Credits balance cannot currently be loaded
            </p>
            <p className="text-xs text-slate-400 max-w-md mx-auto">{error}</p>
          </div>
          <button
            type="button"
            onClick={onRetry}
            className="inline-flex items-center gap-1.5 bg-slate-800 hover:bg-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 text-slate-200 px-3.5 py-1.5 rounded-lg text-xs font-medium transition-colors"
            aria-label="Retry loading Aptlyst Credits"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Retry
          </button>
        </div>
      ) : kind === 'unconfigured' ? (
        <div className="bg-slate-900/50 border border-slate-800 rounded-lg p-6 text-center space-y-2">
          <Layers className="h-7 w-7 text-slate-500 mx-auto" />
          <p className="text-sm font-semibold text-slate-200">
            Aptlyst Credits Balance Unavailable
          </p>
          <p className="text-xs text-slate-400 max-w-md mx-auto">
            Aptlyst Credits tracking is not currently enabled on this instance. No balance is shown because the ledger cannot currently be queried.
          </p>
        </div>
      ) : kind === 'unprovisioned' ? (
        <div className="bg-slate-900/50 border border-slate-800 rounded-lg p-6 text-center space-y-2">
          <Layers className="h-7 w-7 text-slate-500 mx-auto" />
          <p className="text-sm font-semibold text-slate-200">
            No Aptlyst Credits Provisioned Yet
          </p>
          <p className="text-xs text-slate-400 max-w-md mx-auto">
            Aptlyst Credits have not been provisioned for the current billing period. This is separate from a zero balance.
          </p>
        </div>
      ) : credits ? (
        <div className="space-y-5">
          {/* Summary Totals */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 pb-4 border-b border-slate-800/80">
            <div>
              <span className="text-xs text-slate-400 block">Total Available</span>
              <span className="text-2xl font-bold text-slate-100 tabular-nums">
                {formatExactCredits(credits.total_available_credits)}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Consumed</span>
              <span className="text-lg font-semibold text-slate-200 tabular-nums">
                {formatExactCredits(credits.total_consumed_credits)}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Reserved</span>
              <span className="text-lg font-semibold text-slate-200 tabular-nums">
                {formatExactCredits(credits.total_reserved_credits)}
              </span>
            </div>
            <div>
              <span className="text-xs text-slate-400 block">Expired</span>
              <span className="text-lg font-semibold text-slate-200 tabular-nums">
                {formatExactCredits(credits.total_expired_credits)}
              </span>
            </div>
          </div>

          {/* Separate Pools */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <PoolCard
              title="Included Subscription Credits"
              subtitle="Credits granted with your subscription renewal."
              pool={credits.included}
            />
            <PoolCard
              title="Purchased Top-Up Credits"
              subtitle="Additional credits purchased separately from your plan."
              pool={credits.purchased}
            />
          </div>

          {credits.byok_excluded && (
            <p className="text-xs text-slate-400">
              Bring Your Own Key (BYOK) requests are billed directly by your provider and are excluded from Aptlyst Credits.
            </p>
          )}
        </div>
      ) : null}
    </section>
  );
}
