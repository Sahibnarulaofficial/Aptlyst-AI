import { Sidebar } from '@/components/layout/sidebar';
import { MobileNav } from '@/components/layout/mobile-nav';
import { OrganizationProvider } from '@/lib/organization-context';
import { OrganizationGate } from '@/components/organization/organization-gate';

/**
 * Layout for authenticated app pages — includes sidebar and mobile nav.
 * All routes in this group require a valid Supabase session
 * (enforced by proxy.ts before this layout renders).
 */
export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <OrganizationProvider>
      <div className="flex min-h-screen flex-col bg-canvas text-ink md:h-screen md:flex-row md:overflow-hidden">
        <Sidebar />
        <MobileNav />
        <main className="flex-1 overflow-y-auto bg-canvas md:border-l md:border-border-subtle">
          <div className="mx-auto w-full max-w-[1440px]">
            <OrganizationGate>{children}</OrganizationGate>
          </div>
        </main>
      </div>
    </OrganizationProvider>
  );
}
