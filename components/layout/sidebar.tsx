import { createClient } from '@/lib/supabase/server';
import { OrgSwitcher } from '@/components/organization/org-switcher';
import { BrandMark } from './brand-mark';
import { SidebarNav } from './sidebar-nav';
import { LogoutButton } from './logout-button';

export async function Sidebar() {
  const supabase = await createClient();
  const {
    data: { user },
  } = await supabase.auth.getUser();

  const displayName = user?.user_metadata?.full_name as string | undefined;
  const email = user?.email ?? '';
  const initials = displayName
    ? displayName.slice(0, 2).toUpperCase()
    : email.slice(0, 2).toUpperCase() || 'AA';

  return (
    <aside className="sticky top-0 hidden h-screen w-64 shrink-0 flex-col bg-sidebar md:flex">
      <div className="flex h-14 shrink-0 items-center px-5">
        <BrandMark />
      </div>
      <OrgSwitcher />
      <div className="flex-1 overflow-y-auto">
        <SidebarNav />
      </div>
      <div className="shrink-0 space-y-2 border-t border-border-subtle p-3">
        <div className="flex items-center gap-2.5 px-2.5 py-1.5">
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-border-strong bg-surface-elevated">
            <span className="font-mono text-[11px] font-medium text-ink-secondary">
              {initials}
            </span>
          </div>
          <div className="flex min-w-0 flex-col">
            <span className="truncate text-sm font-medium leading-tight text-ink">
              {displayName ?? email}
            </span>
            {displayName && (
              <span className="truncate text-xs leading-tight text-ink-muted">{email}</span>
            )}
          </div>
        </div>
        <LogoutButton />
      </div>
    </aside>
  );
}
