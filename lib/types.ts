export type ChatbotStatus = 'draft' | 'active' | 'inactive';

export interface PublicChatbotConfig {
  id: string;
  name: string;
  welcome_message: string | null;
  primary_color: string | null;
}

export type Chatbot = {
  id: string;
  organization_id: string;
  name: string;
  description: string | null;
  website_url: string | null;
  welcome_message: string | null;
  instructions: string | null;
  primary_color: string | null;
  status: ChatbotStatus;
  conversations_count: number;
  leads_count: number;
  last_active: string | null;
  created_at: string;
  updated_at: string;
};

export type ChatbotCreateInput = {
  name: string;
  description?: string | null;
  website_url?: string | null;
  welcome_message?: string | null;
  instructions?: string | null;
  primary_color?: string | null;
  status?: ChatbotStatus;
};

export type ChatbotUpdateInput = {
  name?: string;
  description?: string | null;
  website_url?: string | null;
  welcome_message?: string | null;
  instructions?: string | null;
  primary_color?: string | null;
  status?: ChatbotStatus;
};

export type MockChatbot = {
  id: string;
  name: string;
  description: string;
  status: 'active' | 'draft' | 'inactive';
  conversationsCount: number;
  leadsCount: number;
  lastActive: string;
  websiteUrl?: string;
  welcomeMessage?: string;
  primaryColor?: string;
};

export type Conversation = {
  id: string;
  chatbotId: string;
  userId: string;
  snippet: string;
  createdAt: string;
};

export type Lead = {
  id: string;
  chatbotId: string;
  email: string;
  name?: string;
  createdAt: string;
};

export type OrganizationRole = "owner" | "admin" | "member";

export type Organization = {
  id: string;
  name: string;
  created_at: string;
  updated_at: string;
};

export type OrganizationWithRole = {
  id: string;
  name: string;
  role: OrganizationRole;
  created_at: string;
  updated_at: string;
};

// ─── Billing Types ────────────────────────────────────────────────────────────

export interface BillingPeriodOut {
  id: string;
  period_start: string;
  period_end: string;
  plan_tier: string;
  monthly_token_quota: number;
  tokens_used: number;
  tokens_reserved: number;
  tokens_remaining: number;
  is_blocked: boolean;
  blocked_reason?: string | null;
}

export interface BillingSubscriptionOut {
  organization_id: string;
  plan_tier: string;
  status: string;
  current_period_start?: string | null;
  current_period_end?: string | null;
  cancel_at_period_end: boolean;
  canceled_at?: string | null;
  past_due_since?: string | null;
  has_stripe_customer: boolean;
  stripe_enabled: boolean;
  billing_period?: BillingPeriodOut | null;
}

export interface StripeCheckoutSessionOut {
  organization_id: string;
  session_id: string;
  checkout_url: string;
}

export interface StripeBillingPortalOut {
  organization_id: string;
  portal_url: string;
}

// ─── Stage F.6.2 — Balance, Sessions & Trial Read Types ─────────────────────

export interface CreditPoolBalanceOut {
  account_id: string;
  pool_type: string;
  status: 'active' | 'closing' | 'closed';
  granted_micro_credits: number;
  granted_credits: string;
  consumed_micro_credits: number;
  consumed_credits: string;
  reserved_micro_credits: number;
  reserved_credits: string;
  expired_micro_credits: number;
  expired_credits: string;
  absorbed_overrun_micro_credits: number;
  absorbed_overrun_credits: string;
  available_micro_credits: number;
  available_credits: string;
  expired_at?: string | null;
}

export interface CreditLedgerEntryOut {
  id: string;
  credit_account_id: string;
  pool_type: string;
  entry_type: string;
  amount_micro_credits: number;
  amount_credits: string;
  provider?: string | null;
  model_name?: string | null;
  conversion_version?: string | null;
  reconciliation_required: boolean;
  reason?: string | null;
  created_at: string;
}

export interface BillingCreditsOut {
  organization_id: string;
  billing_period_id?: string | null;
  status: 'provisioned' | 'unprovisioned';
  ledger_configured: boolean;
  provisioned: boolean;
  micro_credits_per_credit: number;
  included?: CreditPoolBalanceOut | null;
  purchased?: CreditPoolBalanceOut | null;
  total_granted_micro_credits: number;
  total_granted_credits: string;
  total_consumed_micro_credits: number;
  total_consumed_credits: string;
  total_reserved_micro_credits: number;
  total_reserved_credits: string;
  total_expired_micro_credits: number;
  total_expired_credits: string;
  total_available_micro_credits: number;
  total_available_credits: string;
  byok_excluded: boolean;
  entries: CreditLedgerEntryOut[];
  entries_limit?: number | null;
  entries_offset?: number | null;
}

export interface SessionAllowanceOut {
  id: string;
  billing_period_id: string;
  granted_sessions: number;
  consumed_sessions: number;
  remaining_sessions: number;
  status: string;
}

export interface PrepaidSessionPackOut {
  id: string;
  purchase_reference: string;
  granted_sessions: number;
  consumed_sessions: number;
  remaining_sessions: number;
  status: string;
  purchased_at: string;
}

export interface BillingSessionsOut {
  organization_id: string;
  billing_period_id?: string | null;
  period_start?: string | null;
  period_end?: string | null;
  status: 'usable' | 'inactive_preserved' | 'unprovisioned';
  included_allowance_provisioned: boolean;
  included_allowance?: SessionAllowanceOut | null;
  prepaid_packs: PrepaidSessionPackOut[];
  active_pack_count: number;
  included_remaining: number;
  prepaid_remaining: number;
  total_remaining: number;
  usable_now: boolean;
  consumption_order: string;
  inactivity_preserves_prepaid_packs: boolean;
}

export interface BillingTrialOut {
  organization_id: string;
  status: 'active' | 'expired' | 'superseded_by_paid' | 'not_started';
  has_trial: boolean;
  trial_started_at?: string | null;
  trial_ends_at?: string | null;
  server_time: string;
  remaining_seconds?: number | null;
  duration_days: number;
  can_read: boolean;
  can_mutate: boolean;
  is_read_only: boolean;
  ai_available: boolean;
  paid_subscription_active: boolean;
  trial_inference_provider: string;
  reason: string;
}
