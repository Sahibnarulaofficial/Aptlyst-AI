import type { LucideIcon } from 'lucide-react';
import {
  LayoutDashboard,
  Bot,
  BookOpen,
  MessageSquare,
  Users,
  BarChart3,
  Puzzle,
  CreditCard,
  Settings,
} from 'lucide-react';

export interface NavItem {
  name: string;
  href: string;
  icon: LucideIcon;
  comingSoon?: boolean;
}

export interface NavGroup {
  label: string;
  items: NavItem[];
}

export const navGroups: NavGroup[] = [
  {
    label: 'Core',
    items: [
      { name: 'Overview', href: '/dashboard', icon: LayoutDashboard },
      { name: 'Chatbots', href: '/chatbots', icon: Bot },
    ],
  },
  {
    label: 'Operations',
    items: [
      { name: 'Knowledge', href: '/knowledge', icon: BookOpen, comingSoon: true },
      { name: 'Conversations', href: '/conversations', icon: MessageSquare, comingSoon: true },
      { name: 'Analytics', href: '/analytics', icon: BarChart3, comingSoon: true },
      { name: 'Leads', href: '/leads', icon: Users, comingSoon: true },
    ],
  },
  {
    label: 'Workspace',
    items: [
      { name: 'Integrations', href: '/integrations', icon: Puzzle, comingSoon: true },
      { name: 'Billing', href: '/billing', icon: CreditCard },
      { name: 'Settings', href: '/settings', icon: Settings, comingSoon: true },
    ],
  },
];

/** Flat list preserved for backward compatibility with existing consumers. */
export const navItems: NavItem[] = navGroups.flatMap((group) => group.items);
