import type {
  BillingCreditsOut,
  BillingSessionsOut,
  BillingSubscriptionOut,
  BillingTrialOut,
  Chatbot,
  ChatbotCreateInput,
  ChatbotUpdateInput,
  Organization,
  OrganizationWithRole,
  PublicChatbotConfig,
  StripeBillingPortalOut,
  StripeCheckoutSessionOut,
} from '@/lib/types';

/**
 * Frontend-to-backend API client for Aptlyst AI.
 * Handles forwarding authenticated Supabase sessions to the FastAPI backend.
 */

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

export class ApiError extends Error {
  status: number;
  data?: unknown;

  constructor(status: number, message: string, data?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

export interface FetchOptions extends Omit<RequestInit, 'headers'> {
  token?: string;
  headers?: Record<string, string> | Headers;
  skipAuth?: boolean;
}

/**
 * Perform an authenticated request to the FastAPI backend.
 * If token is omitted, it attempts to resolve the session token from Supabase
 * (unless skipAuth is true).
 */
export async function apiFetch<T>(
  endpoint: string,
  options: FetchOptions = {},
): Promise<T> {
  const { token, headers: customHeaders, skipAuth, ...fetchInit } = options;

  let accessToken = token;

  if (!accessToken && !skipAuth) {
    if (typeof window !== 'undefined') {
      try {
        const { createClient } = await import('./supabase/client');
        const supabase = createClient();
        const { data } = await supabase.auth.getSession();
        accessToken = data.session?.access_token;
      } catch {
        // Fallback if browser client is unavailable
      }
    }
  }

  const headers = new Headers(customHeaders);
  if (accessToken) {
    headers.set('Authorization', `Bearer ${accessToken}`);
  }
  if (!headers.has('Content-Type') && !(fetchInit.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json');
  }

  const cleanBase = API_BASE_URL.replace(/\/$/, '');
  const cleanEndpoint = endpoint.startsWith('/') ? endpoint : `/${endpoint}`;
  const url = `${cleanBase}${cleanEndpoint}`;

  const response = await fetch(url, {
    ...fetchInit,
    headers,
  });

  if (!response.ok) {
    let errorDetail = `Request failed with status ${response.status}`;
    let errorData: unknown = undefined;
    try {
      errorData = await response.json();
      if (
        typeof errorData === 'object' &&
        errorData !== null &&
        'detail' in errorData
      ) {
        errorDetail = String((errorData as { detail: unknown }).detail);
      }
    } catch {
      // Response was not JSON
    }
    throw new ApiError(response.status, errorDetail, errorData);
  }

  if (response.status === 204) {
    return undefined as unknown as T;
  }

  return response.json() as Promise<T>;
}

// ─── Organization API Methods ────────────────────────────────────────────────

export async function listOrganizations(token?: string): Promise<OrganizationWithRole[]> {
  return apiFetch<OrganizationWithRole[]>('/api/v1/organizations', {
    method: 'GET',
    token,
  });
}

export async function setupOrganization(
  name: string,
  token?: string,
): Promise<Organization> {
  return apiFetch<Organization>('/api/v1/organizations/setup', {
    method: 'POST',
    body: JSON.stringify({ name }),
    token,
  });
}

export async function getOrganization(
  orgId: string,
  token?: string,
): Promise<Organization> {
  return apiFetch<Organization>(`/api/v1/organizations/${orgId}`, {
    method: 'GET',
    token,
  });
}

export async function updateOrganization(
  orgId: string,
  name: string,
  token?: string,
): Promise<Organization> {
  return apiFetch<Organization>(`/api/v1/organizations/${orgId}`, {
    method: 'PATCH',
    body: JSON.stringify({ name }),
    token,
  });
}

// ─── Chatbot API Methods ─────────────────────────────────────────────────────

export async function listChatbots(
  orgId: string,
  token?: string,
): Promise<Chatbot[]> {
  return apiFetch<Chatbot[]>(`/api/v1/organizations/${orgId}/chatbots`, {
    method: 'GET',
    token,
  });
}

export async function createChatbot(
  orgId: string,
  payload: ChatbotCreateInput,
  token?: string,
): Promise<Chatbot> {
  return apiFetch<Chatbot>(`/api/v1/organizations/${orgId}/chatbots`, {
    method: 'POST',
    body: JSON.stringify(payload),
    token,
  });
}

export async function getChatbot(
  orgId: string,
  botId: string,
  token?: string,
): Promise<Chatbot> {
  return apiFetch<Chatbot>(`/api/v1/organizations/${orgId}/chatbots/${botId}`, {
    method: 'GET',
    token,
  });
}

export async function updateChatbot(
  orgId: string,
  botId: string,
  payload: ChatbotUpdateInput,
  token?: string,
): Promise<Chatbot> {
  return apiFetch<Chatbot>(`/api/v1/organizations/${orgId}/chatbots/${botId}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
    token,
  });
}

export async function deleteChatbot(
  orgId: string,
  botId: string,
  token?: string,
): Promise<void> {
  return apiFetch<void>(`/api/v1/organizations/${orgId}/chatbots/${botId}`, {
    method: 'DELETE',
    token,
  });
}

// ─── Public Chatbot API Methods ──────────────────────────────────────────────

export async function getPublicChatbot(
  botId: string,
): Promise<PublicChatbotConfig> {
  return apiFetch<PublicChatbotConfig>(`/api/v1/public/chatbots/${botId}`, {
    method: 'GET',
    skipAuth: true,
  });
}

// ─── Billing API Methods ─────────────────────────────────────────────────────

export async function getBillingSubscription(
  orgId: string,
  token?: string,
): Promise<BillingSubscriptionOut> {
  return apiFetch<BillingSubscriptionOut>(
    `/api/v1/organizations/${orgId}/billing/subscription`,
    {
      method: 'GET',
      token,
    },
  );
}

export async function createCheckoutSession(
  orgId: string,
  token?: string,
): Promise<StripeCheckoutSessionOut> {
  return apiFetch<StripeCheckoutSessionOut>(
    `/api/v1/organizations/${orgId}/billing/checkout-session`,
    {
      method: 'POST',
      token,
    },
  );
}

export async function createBillingPortalSession(
  orgId: string,
  token?: string,
): Promise<StripeBillingPortalOut> {
  return apiFetch<StripeBillingPortalOut>(
    `/api/v1/organizations/${orgId}/billing/portal`,
    {
      method: 'POST',
      token,
    },
  );
}

// ─── Stage F.6.2 — Read-Only Balance, Sessions & Trial API Methods ──────────

export interface BillingCreditsQueryOptions {
  token?: string;
  includeEntries?: boolean;
  poolType?: 'included' | 'purchased';
  limit?: number;
  offset?: number;
}

export async function getBillingCredits(
  orgId: string,
  options: BillingCreditsQueryOptions = {},
): Promise<BillingCreditsOut> {
  const params = new URLSearchParams();
  if (options.includeEntries) {
    params.set('include_entries', 'true');
  }
  if (options.poolType) {
    params.set('pool_type', options.poolType);
  }
  if (options.limit !== undefined) {
    params.set('limit', String(options.limit));
  }
  if (options.offset !== undefined) {
    params.set('offset', String(options.offset));
  }
  const qs = params.toString();
  const safeOrgId = encodeURIComponent(orgId);
  const path = `/api/v1/organizations/${safeOrgId}/billing/credits${qs ? `?${qs}` : ''}`;

  return apiFetch<BillingCreditsOut>(path, {
    method: 'GET',
    token: options.token,
  });
}

export async function getBillingSessions(
  orgId: string,
  token?: string,
): Promise<BillingSessionsOut> {
  const safeOrgId = encodeURIComponent(orgId);
  return apiFetch<BillingSessionsOut>(
    `/api/v1/organizations/${safeOrgId}/billing/sessions`,
    {
      method: 'GET',
      token,
    },
  );
}

export async function getBillingTrial(
  orgId: string,
  token?: string,
): Promise<BillingTrialOut> {
  const safeOrgId = encodeURIComponent(orgId);
  return apiFetch<BillingTrialOut>(
    `/api/v1/organizations/${safeOrgId}/billing/trial`,
    {
      method: 'GET',
      token,
    },
  );
}
