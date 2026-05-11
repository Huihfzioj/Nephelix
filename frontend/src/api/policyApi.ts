import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

// ── JWT helpers ───────────────────────────────────────────────────────────────

function parseJwtPayload(token: string): Record<string, unknown> {
  try {
    const b64 = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(b64));
  } catch {
    return {};
  }
}

/** Extract user_id and org_id from the stored JWT + session. */
export function getAuthIds(): { userId: string | null; orgId: string | null } {
  const token    = sessionStorage.getItem('nephelix_auth_token');
  const storedOrgId = sessionStorage.getItem('nephelix_org_id');
  if (!token) return { userId: null, orgId: storedOrgId };
  const p      = parseJwtPayload(token);
  const userId = (p.sub as string) || null;
  const orgIds = p.org_ids as string[] | undefined;
  return {
    userId,
    orgId: storedOrgId || orgIds?.[0] || null,
  };
}

/** Return true if the stored auth user has the admin role. */
export function isAdmin(): boolean {
  try {
    const raw = sessionStorage.getItem('nephelix_auth_user');
    if (!raw) return false;
    return JSON.parse(raw)?.role === 'admin';
  } catch {
    return false;
  }
}

/** Return the current user's email from sessionStorage. */
export function getCurrentUserEmail(): string {
  try {
    const raw = sessionStorage.getItem('nephelix_auth_user');
    return raw ? (JSON.parse(raw)?.email ?? '') : '';
  } catch {
    return '';
  }
}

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
  created_by?: string;
  tags?: string;
  is_admin?: boolean;
}

export interface PolicyResponse {
  id: string;
  name: string;
  description: string;
  provider: string;
  blob_path: string;
  scope: string;
  adoption_status: string;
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

export interface PolicyAdoptionRequestResponse {
  id: string;
  policy_id: string;
  policy_name: string;
  requester_id: string;
  requester_email: string;
  org_id: string;
  status: 'pending' | 'approved' | 'rejected';
  admin_note?: string;
  created_at: string;
  reviewed_at?: string;
  reviewed_by?: string;
  member_acknowledged: boolean;
}

export async function adoptPolicyForOrg(
  policyId: string,
  orgPolicyMode?: 'mandatory' | 'optional',
): Promise<PolicyResponse> {
  const { data } = await http.post<PolicyResponse>(
    `/policies/${policyId}/adopt-org`,
    { org_policy_mode: orgPolicyMode ?? null },
  );
  return data;
}

export async function makePolicyPersonal(
  policyId: string,
): Promise<PolicyResponse> {
  const { data } = await http.post<PolicyResponse>(
    `/policies/${policyId}/make-personal`,
  );
  return data;
}

// ── Adoption API ──────────────────────────────────────────────────────────────

export async function requestAdoption(
  policyId: string,
): Promise<PolicyAdoptionRequestResponse> {
  const { userId, orgId } = getAuthIds();
  const email = getCurrentUserEmail();
  const { data } = await http.post<PolicyAdoptionRequestResponse>(
    `/policies/${policyId}/request-adoption`,
    {
      requester_id:    userId ?? '',
      requester_email: email,
      org_id:          orgId ?? 'org_demo',
    },
  );
  return data;
}

export async function listAdoptionRequests(
  orgId?: string,
): Promise<PolicyAdoptionRequestResponse[]> {
  const { orgId: authOrgId } = getAuthIds();
  const { data } = await http.get<PolicyAdoptionRequestResponse[]>(
    '/policies/adoption-requests',
    { params: { org_id: orgId ?? authOrgId ?? 'org_demo' } },
  );
  return data;
}

export async function reviewAdoptionRequest(
  requestId: string,
  approved: boolean,
  adminNote?: string,
  orgPolicyMode?: 'mandatory' | 'optional',
): Promise<PolicyAdoptionRequestResponse> {
  const { userId } = getAuthIds();
  const email = getCurrentUserEmail();
  const { data } = await http.post<PolicyAdoptionRequestResponse>(
    `/policies/adoption-requests/${requestId}/review`,
    {
      approved,
      admin_note:    adminNote ?? null,
      reviewer_id:   userId ?? '',
      reviewer_email: email,
      org_policy_mode: orgPolicyMode ?? null,
    },
  );
  return data;
}

export async function acknowledgeRejection(
  policyId: string,
  keep: boolean,
): Promise<void> {
  const { userId } = getAuthIds();
  await http.post(
    `/policies/${policyId}/acknowledge-rejection`,
    null,
    { params: { keep, requester_id: userId ?? '' } },
  );
}



// ── Policy API ────────────────────────────────────────────────────────────────

export async function generatePolicy(
  req: Omit<PolicyGenerateRequest, 'org_id'> & { org_id?: string }
): Promise<PolicyGenerateResponse> {
  const { orgId } = getAuthIds();
  const { data } = await http.post<PolicyGenerateResponse>('/policies/generate', {
    org_id: orgId ?? 'org_demo',
    ...req,
  });
  return data;
}

export async function validatePolicy(regoCode: string): Promise<PolicyValidationResult> {
  const { data } = await http.post<PolicyValidationResult>(
    '/policies/validate',
    null,
    { params: { rego_code: regoCode } }
  );
  return data;
}

export async function createPolicy(
  payload: Omit<PolicyCreate, 'org_id' | 'created_by'> & { org_id?: string; created_by?: string }
): Promise<PolicyResponse> {
  const { orgId, userId } = getAuthIds();
  const { data } = await http.post<PolicyResponse>('/policies/', {
    org_id: orgId ?? 'org_demo',
    created_by: userId ?? undefined,
    ...payload,
  });
  return data;
}

/**
 * List org-wide policies visible to the current user.
 * Pass created_by to narrow results to one user's personal policies.
 */
export async function listPolicies(opts?: {
  orgId?: string;
  createdBy?: string;
  provider?: string;
  enabledOnly?: boolean;
}): Promise<PolicyResponse[]> {
  const { orgId: authOrgId } = getAuthIds();
  const orgId = opts?.orgId ?? authOrgId ?? 'org_demo';
  const params: Record<string, unknown> = {
    org_id: orgId,
    enabled_only: opts?.enabledOnly ?? false,
  };
  if (opts?.createdBy) params.created_by = opts.createdBy;
  if (opts?.provider) params.provider = opts.provider;
  const { data } = await http.get<{ total: number; policies: PolicyResponse[] }>(
    '/policies/',
    { params }
  );
  return data.policies;
}

export async function getPolicy(policyId: string): Promise<PolicyDetailResponse> {
  const { data } = await http.get<PolicyDetailResponse>(`/policies/${policyId}`);
  return data;
}

export async function togglePolicy(policyId: string, enabled: boolean): Promise<PolicyResponse> {
  const { data } = await http.put<PolicyResponse>(`/policies/${policyId}`, { enabled });
  return data;
}

export async function updatePolicy(
  policyId: string,
  payload: Partial<Pick<PolicyCreate, 'name' | 'description' | 'rego_code' | 'tags'>> & { enabled?: boolean },
): Promise<PolicyResponse> {
  const { data } = await http.put<PolicyResponse>(`/policies/${policyId}`, payload);
  return data;
}

export async function deletePolicy(policyId: string): Promise<void> {
  await http.delete(`/policies/${policyId}`);
}
