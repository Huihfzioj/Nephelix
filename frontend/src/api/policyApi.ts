/**
 * Policy API client
 * Base: http://localhost:8000  (FastAPI backend)
 * All endpoints: /api/v1/policies/...
 */

const BASE = import.meta.env.VITE_API_URL ?? 'http://localhost:8000';
const DEFAULT_ORG = 'org_demo';

// ── Types mirroring the backend schemas ──────────────────────────────────────

export interface PolicyGenerateRequest {
  description: string;
  provider: 'aws' | 'azure' | 'gcp';
  org_id: string;
  name?: string;
}

export interface PolicyGenerateResponse {
  generated_id: string;
  name: string;
  rego_code: string;
  validation: Record<string, unknown>;
  message: string;
}

export interface PolicyCreate {
  name: string;
  description: string;
  provider: 'aws' | 'azure' | 'gcp';
  rego_code: string;
  org_id: string;
  tags?: string;
}

export interface PolicyResponse {
  id: string;
  name: string;
  description: string;
  provider: string;
  blob_path: string;
  enabled: boolean;
  version: number;
  created_by: string;
  created_at: string;
  updated_at: string;
  download_url?: string;
  tags?: string;
}

export interface PolicyDetailResponse extends PolicyResponse {
  rego_code: string;
}

export interface PolicyValidationResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
}

// ── Helpers ───────────────────────────────────────────────────────────────────

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...options?.headers },
    ...options,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }
  return res.json() as Promise<T>;
}

// ── Policy API ────────────────────────────────────────────────────────────────

/**
 * Generate a Rego policy using the LLM backend.
 */
export async function generatePolicy(
  req: Omit<PolicyGenerateRequest, 'org_id'> & { org_id?: string }
): Promise<PolicyGenerateResponse> {
  return request<PolicyGenerateResponse>('/api/v1/policies/generate', {
    method: 'POST',
    body: JSON.stringify({ org_id: DEFAULT_ORG, ...req }),
  });
}

/**
 * Validate Rego code syntax via the backend.
 * The backend expects `rego_code` as a query parameter.
 */
export async function validatePolicy(
  regoCode: string
): Promise<PolicyValidationResult> {
  const params = new URLSearchParams({ rego_code: regoCode });
  return request<PolicyValidationResult>(`/api/v1/policies/validate?${params}`, {
    method: 'POST',
  });
}

/**
 * Persist a reviewed / generated policy to the backend.
 */
export async function createPolicy(
  data: Omit<PolicyCreate, 'org_id'> & { org_id?: string }
): Promise<PolicyResponse> {
  return request<PolicyResponse>('/api/v1/policies/', {
    method: 'POST',
    body: JSON.stringify({ org_id: DEFAULT_ORG, ...data }),
  });
}

/**
 * List all policies for the default org.
 */
export async function listPolicies(orgId = DEFAULT_ORG): Promise<PolicyResponse[]> {
  const data = await request<{ total: number; policies: PolicyResponse[] }>(
    `/api/v1/policies/?org_id=${encodeURIComponent(orgId)}&enabled_only=false`
  );
  return data.policies;
}

/**
 * Toggle a policy's enabled state.
 */
export async function togglePolicy(
  policyId: string,
  enabled: boolean
): Promise<PolicyResponse> {
  return request<PolicyResponse>(`/api/v1/policies/${policyId}`, {
    method: 'PUT',
    body: JSON.stringify({ enabled }),
  });
}
