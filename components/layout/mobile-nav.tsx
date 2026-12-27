'use client';

import { useEffect, useRef, useState } from 'react';
import { Menu, X } from 'lucide-react';
import { OrgSwitcher } from '@/components/organization/org-switcher';
import { BrandMark } from './brand-mark';
import { SidebarNav } from './sidebar-nav';
import { LogoutButton } from './logout-button';

export function MobileNav() {
  const [open, setOpen] = useState(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const drawerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;

    const drawer = drawerRef.current;
    if (drawer) {
      const firstFocusable = drawer.querySelector<HTMLElement>(
        'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      (firstFocusable ?? drawer).focus();
    }

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.preventDefault();
        setOpen(false);
        toggleRef.current?.focus();
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open]);

  function handleClose() {
    setOpen(false);
    toggleRef.current?.focus();
  }

  return (
    <div className="md:hidden">
      <header className="flex h-14 items-center justify-between border-b border-border-subtle bg-sidebar px-4">
        <BrandMark />
        <button
          ref={toggleRef}
          type="button"
          onClick={() => setOpen((prev) => !prev)}
          aria-expanded={open}
          aria-controls="mobile-nav-drawer"
          aria-label={open ? 'Close navigation menu' : 'Open navigation menu'}
          className="inline-flex h-9 w-9 items-center justify-center rounded-md border border-transparent text-ink-secondary transition-colors hover:border-border-subtle hover:bg-surface hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand"
        >
          {open ? (
            <X className="h-5 w-5" strokeWidth={1.5} aria-hidden="true" />
          ) : (
            <Menu className="h-5 w-5" strokeWidth={1.5} aria-hidden="true" />
          )}
        </button>
      </header>

      {open && (
        <div
          ref={drawerRef}
          tabIndex={-1}
          id="mobile-nav-drawer"
          role="dialog"
          aria-modal="true"
          aria-label="Navigation menu"
          className="fixed inset-x-0 bottom-0 top-14 z-50 flex flex-col bg-sidebar focus:outline-none"
        >
          <OrgSwitcher />
          <div className="flex-1 overflow-y-auto">
            <SidebarNav onNavigate={handleClose} />
          </div>
          <div className="shrink-0 border-t border-border-subtle p-3">
            <LogoutButton />
          </div>
        </div>
      )}
    </div>
  );
}
