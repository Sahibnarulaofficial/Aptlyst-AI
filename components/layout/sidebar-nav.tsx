'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { cn } from '@/lib/utils';
import { navGroups } from '@/lib/navigation';

function isRouteActive(pathname: string, href: string): boolean {
  if (href === '/dashboard') {
    return pathname === '/dashboard' || pathname === '/';
  }
  return pathname === href || pathname.startsWith(`${href}/`);
}

export interface SidebarNavProps {
  onNavigate?: () => void;
  className?: string;
}

export function SidebarNav({ onNavigate, className }: SidebarNavProps) {
  const pathname = usePathname();

  return (
    <nav aria-label="Primary navigation" className={cn('px-3 pb-4', className)}>
      {navGroups.map((group, groupIndex) => (
        <div key={group.label} className={groupIndex === 0 ? 'mt-3' : 'mt-6'}>
          <div className="mb-2 px-2.5 text-xs font-medium text-ink-muted">
            {group.label}
          </div>
          <ul className="space-y-0.5">
            {group.items.map((item) => {
              const active = isRouteActive(pathname, item.href);
              const Icon = item.icon;
              return (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    onClick={onNavigate}
                    aria-current={active ? 'page' : undefined}
                    className={cn(
                      'group flex h-9 items-center justify-between gap-2 rounded-md border px-2.5 text-sm font-medium',
                      'transition-[color,background-color,border-color] duration-150 ease-[var(--aptlyst-ease)]',
                      'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand focus-visible:ring-offset-1 focus-visible:ring-offset-sidebar',
                      active
                        ? 'border-border-subtle bg-surface-elevated text-ink shadow-[inset_0_1px_0_rgba(248,238,223,0.06)]'
                        : 'border-transparent text-ink-secondary hover:bg-surface hover:text-ink',
                    )}
                  >
                    <span className="flex min-w-0 items-center gap-2.5">
                      <Icon
                        className={cn(
                          'h-4 w-4 shrink-0',
                          active ? 'text-sand' : 'text-ink-muted group-hover:text-ink-secondary',
                        )}
                        strokeWidth={1.5}
                        aria-hidden="true"
                      />
                      <span className="truncate">{item.name}</span>
                    </span>
                    {item.comingSoon ? (
                      <span className="shrink-0 font-mono text-[11px] font-normal text-ink-muted">
                        Soon
                      </span>
                    ) : active ? (
                      <span
                        className="h-1.5 w-1.5 shrink-0 rounded-full bg-sand"
                        aria-hidden="true"
                      />
                    ) : null}
                  </Link>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </nav>
  );
}
