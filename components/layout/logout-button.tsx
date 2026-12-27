'use client';

import { useRouter } from 'next/navigation';
import { LogOut } from 'lucide-react';
import { createClient } from '@/lib/supabase/client';

export function LogoutButton() {
  const router = useRouter();

  async function handleLogout() {
    const supabase = createClient();
    await supabase.auth.signOut();
    router.push('/login');
    router.refresh();
  }

  return (
    <button
      type="button"
      onClick={handleLogout}
      className="flex h-9 w-full items-center gap-2.5 rounded-md px-2.5 text-sm font-medium text-ink-muted transition-colors duration-150 ease-[var(--aptlyst-ease)] hover:bg-surface hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand"
    >
      <LogOut className="h-4 w-4 shrink-0" strokeWidth={1.5} aria-hidden="true" />
      <span>Sign out</span>
    </button>
  );
}
