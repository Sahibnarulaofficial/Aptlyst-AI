'use client';

import React, { useState, useRef, useEffect } from 'react';
import Link from 'next/link';
import {
  Building2,
  ChevronDown,
  Check,
  Plus,
  AlertCircle,
  ArrowUpRight,
} from 'lucide-react';
import { useOrganization } from '@/lib/organization-context';
import { ApiError } from '@/lib/api';
import { createClient } from '@/lib/supabase/client';
import { cn } from '@/lib/utils';
import { Button, Dialog, Input, Label } from '@/components/ui';

function isPaidEntitlement(appMetadata?: Record<string, unknown> | null): boolean {
  if (!appMetadata) return false;

  const isPaidVal = appMetadata.is_paid;
  const rawPlan =
    typeof appMetadata.plan === 'string' ? appMetadata.plan.trim().toLowerCase() : 'free';
  const rawStatus =
    typeof appMetadata.subscription_status === 'string'
      ? appMetadata.subscription_status.trim().toLowerCase()
      : null;

  const inactiveStatuses = new Set([
    'canceled',
    'past_due',
    'unpaid',
    'incomplete',
    'incomplete_expired',
  ]);

  // Explicit revocation
  if (isPaidVal === false) return false;
  if (rawStatus && inactiveStatuses.has(rawStatus)) return false;

  // Positive grants
  if (isPaidVal === true) return true;
  if (rawPlan === 'pro' || rawPlan === 'enterprise') {
    if (!rawStatus || rawStatus === 'active' || rawStatus === 'trialing') {
      return true;
    }
  }

  return false;
}

export function OrgSwitcher() {
  const {
    organizations,
    currentOrg,
    setCurrentOrgId,
    createOrganization,
    isCreating,
  } = useOrganization();

  const [isOpen, setIsOpen] = useState(false);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [newOrgName, setNewOrgName] = useState('');
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [isPaidPlan, setIsPaidPlan] = useState<boolean | null>(null);

  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let ignore = false;
    async function checkPlan() {
      try {
        const supabase = createClient();
        const { data } = await supabase.auth.getSession();
        if (ignore) return;
        const appMetadata = data.session?.user?.app_metadata;
        setIsPaidPlan(isPaidEntitlement(appMetadata));
      } catch {
        // Fail-closed on lookup failure
        if (!ignore) setIsPaidPlan(false);
      }
    }
    checkPlan();
    return () => {
      ignore = true;
    };
  }, []);

  useEffect(() => {
    if (!isOpen) return;

    function handleClickOutside(event: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    }

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        setIsOpen(false);
      }
    }

    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', handleKeyDown);

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [isOpen]);

  if (!currentOrg) return null;

  const ownedOrgCount = organizations.filter((org) => org.role === 'owner').length;
  const isOwner = ownedOrgCount >= 1;

  // Fail-closed: An owner without confirmed paid status is treated as at the limit.
  const isLimitReached =
    (isOwner && isPaidPlan !== true) ||
    Boolean(
      dialogError &&
        (dialogError.toLowerCase().includes('free plan') ||
          dialogError.toLowerCase().includes('upgrade') ||
          dialogError.toLowerCase().includes('limit')),
    );

  async function handleCreateSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (isCreating) return;

    if (isLimitReached) {
      setDialogError(
        'Free plan is limited to 1 organization. Upgrade to create more organizations.',
      );
      return;
    }

    const trimmed = newOrgName.trim();
    if (!trimmed) {
      setDialogError('Organization name is required.');
      return;
    }

    setDialogError(null);

    try {
      await createOrganization(trimmed);
      setIsCreateOpen(false);
      setNewOrgName('');
    } catch (err: unknown) {
      const message =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to create organization';
      setDialogError(message);
    }
  }

  return (
    <div
      ref={containerRef}
      className="relative border-y border-border-subtle px-3 py-2.5"
    >
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        aria-expanded={isOpen}
        aria-haspopup="listbox"
        aria-controls="org-switcher-menu"
        className={cn(
          'flex w-full items-center justify-between gap-2 rounded-lg border px-2 py-1.5 text-left',
          'transition-[color,background-color,border-color] duration-150 ease-[var(--aptlyst-ease)]',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand',
          isOpen
            ? 'border-border-strong bg-surface-elevated'
            : 'border-transparent hover:border-border-subtle hover:bg-surface',
        )}
      >
        <div className="flex min-w-0 items-center gap-2.5">
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-border-subtle bg-surface-elevated text-ink-secondary">
            <Building2 className="h-4 w-4" strokeWidth={1.5} aria-hidden="true" />
          </div>
          <div className="flex min-w-0 flex-col">
            <span className="truncate text-sm font-medium leading-tight text-ink">
              {currentOrg.name}
            </span>
            <span className="mt-0.5 truncate text-xs capitalize leading-tight text-ink-muted">
              {currentOrg.role}
            </span>
          </div>
        </div>
        <ChevronDown
          className={cn(
            'h-4 w-4 shrink-0 text-ink-muted transition-transform duration-150 ease-[var(--aptlyst-ease)]',
            isOpen && 'rotate-180 text-ink',
          )}
          strokeWidth={1.5}
          aria-hidden="true"
        />
      </button>

      {isOpen && (
        <div
          id="org-switcher-menu"
          role="listbox"
          aria-label="Select organization"
          className="absolute left-3 right-3 top-full z-40 mt-1.5 space-y-1 rounded-xl border border-border-strong bg-surface p-1.5"
        >
          <div className="flex items-center justify-between px-2 py-1 text-xs font-medium text-ink-muted">
            <span>Organizations</span>
            <span className="font-mono tabular-nums">{organizations.length}</span>
          </div>

          <div className="max-h-56 space-y-0.5 overflow-y-auto">
            {organizations.map((org) => {
              const isSelected = org.id === currentOrg.id;
              return (
                <button
                  key={org.id}
                  role="option"
                  aria-selected={isSelected}
                  type="button"
                  onClick={() => {
                    setCurrentOrgId(org.id);
                    setIsOpen(false);
                  }}
                  className={cn(
                    'flex w-full items-center justify-between gap-2 rounded-md border px-2 py-2 text-left text-sm transition-colors',
                    'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand',
                    isSelected
                      ? 'border-border-subtle bg-surface-elevated text-ink'
                      : 'border-transparent text-ink-secondary hover:bg-surface-elevated/60 hover:text-ink',
                  )}
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <Building2
                      className={cn(
                        'h-4 w-4 shrink-0',
                        isSelected ? 'text-sand' : 'text-ink-muted',
                      )}
                      strokeWidth={1.5}
                      aria-hidden="true"
                    />
                    <div className="flex min-w-0 flex-col">
                      <span className="truncate font-medium leading-tight">{org.name}</span>
                      <span className="text-xs capitalize leading-tight text-ink-muted">
                        {org.role}
                      </span>
                    </div>
                  </div>
                  {isSelected && (
                    <Check className="h-4 w-4 shrink-0 text-sand" strokeWidth={1.5} aria-hidden="true" />
                  )}
                </button>
              );
            })}
          </div>

          {organizations.length === 1 && (
            <p className="border-t border-border-subtle px-2 pb-1 pt-2 text-xs leading-4 text-ink-muted">
              Only 1 organization available.{' '}
              {isOwner && isPaidPlan !== true
                ? 'Upgrade to create more organizations.'
                : 'Create another organization to switch.'}
            </p>
          )}

          <div className="mt-1 border-t border-border-subtle pt-1">
            <button
              type="button"
              onClick={() => {
                setIsOpen(false);
                setIsCreateOpen(true);
                setNewOrgName('');
                setDialogError(null);
              }}
              className="flex h-8 w-full items-center gap-2 rounded-md px-2 text-left text-xs font-medium text-sand transition-colors hover:bg-sand-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand"
            >
              <Plus className="h-4 w-4 shrink-0" strokeWidth={1.5} aria-hidden="true" />
              <span>Create organization</span>
            </button>
          </div>
        </div>
      )}

      <Dialog
        open={isCreateOpen}
        onClose={() => {
          if (!isCreating) {
            setIsCreateOpen(false);
            setDialogError(null);
          }
        }}
        closeDisabled={isCreating}
        title="Create organization"
        description={
          isLimitReached
            ? undefined
            : 'Enter a name for your new organization workspace.'
        }
        footer={
          <>
            <Button
              variant="ghost"
              size="sm"
              disabled={isCreating}
              onClick={() => {
                setIsCreateOpen(false);
                setDialogError(null);
              }}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              form="create-org-form"
              variant="primary"
              size="sm"
              loading={isCreating}
              disabled={!newOrgName.trim() || isLimitReached}
            >
              {isLimitReached ? 'Upgrade required' : 'Create organization'}
            </Button>
          </>
        }
      >
        <div className="space-y-4">
          {isLimitReached && (
            <div
              data-testid="upgrade-prompt-card"
              className="space-y-2 rounded-lg border border-warning/30 bg-warning-soft p-3 text-xs"
            >
              <div className="flex items-start gap-2 font-medium text-warning">
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" strokeWidth={1.5} aria-hidden="true" />
                <span>Free plan limit reached</span>
              </div>
              <p className="pl-6 leading-5 text-ink-secondary">
                Free accounts can own up to 1 organization. To create and manage additional
                organizations, contact your administrator to provision a paid plan.
              </p>
              <div className="pl-6 pt-1">
                <Link
                  href="/billing"
                  onClick={() => {
                    setIsCreateOpen(false);
                    setDialogError(null);
                  }}
                  className="inline-flex h-8 items-center gap-1.5 rounded-md bg-sand px-3 text-xs font-medium text-sand-ink transition-colors hover:bg-sand-hover"
                >
                  <span>View billing</span>
                  <ArrowUpRight className="h-3.5 w-3.5" strokeWidth={1.5} aria-hidden="true" />
                </Link>
              </div>
            </div>
          )}

          {dialogError && !isLimitReached && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-danger/30 bg-danger-soft p-2.5 text-xs text-danger"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" strokeWidth={1.5} aria-hidden="true" />
              <span>{dialogError}</span>
            </div>
          )}

          <form id="create-org-form" onSubmit={handleCreateSubmit} className="space-y-1.5">
            <Label htmlFor="new-org-name" required>
              Organization name
            </Label>
            <Input
              id="new-org-name"
              type="text"
              required
              autoFocus
              maxLength={255}
              disabled={isCreating || isLimitReached}
              value={newOrgName}
              onChange={(e) => {
                setNewOrgName(e.target.value);
                if (dialogError) setDialogError(null);
              }}
              placeholder="Acme Corp"
            />
          </form>
        </div>
      </Dialog>
    </div>
  );
}
