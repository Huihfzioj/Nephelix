import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface Pool {
  id: string;
  name: string;
  description: string | null;
  parent_id: string | null;
  user_id: string | null;
  org_id: string | null;
  monthly_budget_usd: number | null;
  daily_budget_usd: number | null;
  total_budget_usd: number | null;
  color: string | null;
  created_at: string;
}

export interface PoolCreate {
  name: string;
  description?: string;
  parent_id?: string;
  monthly_budget_usd?: number;
  daily_budget_usd?: number;
  total_budget_usd?: number;
  color?: string;
  org_id?: string;
}

export interface ConstraintViolation {
  type: 'daily_budget' | 'total_budget';
  limit_usd: number;
  actual_usd: number;
  message: string;
}

export interface PoolRule {
  id: string;
  pool_id: string;
  rule_type: 'tag' | 'account' | 'cloud_type' | 'name_pattern';
  tag_key: string | null;
  tag_value: string | null;
  account_id: string | null;
  cloud_type: string | null;
  name_pattern: string | null;
  priority: number;
  created_at: string;
}

export interface RuleCreate {
  rule_type: 'tag' | 'account' | 'cloud_type' | 'name_pattern';
  tag_key?: string;
  tag_value?: string;
  account_id?: string;
  cloud_type?: string;
  name_pattern?: string;
  priority?: number;
}

export interface PoolAssignment {
  id: string;
  pool_id: string;
  cloud_account_id: string;
  resource_id: string;
  resource_type: string;
  resource_name: string | null;
  assigned_at: string;
  assigned_by: string;
  cost_usd: number | null;
}

export interface AssignmentCreate {
  cloud_account_id: string;
  resource_id: string;
  resource_type: string;
  resource_name?: string;
  cost_usd?: number;
}

export interface ChargebackEntry {
  pool_id: string;
  name: string;
  description: string | null;
  parent_id: string | null;
  color: string | null;
  monthly_budget_usd: number | null;
  daily_budget_usd: number | null;
  total_budget_usd: number | null;
  total_cost_usd: number;
  daily_avg_usd: number;
  budget_pct: number | null;
  resource_count: number;
  rule_count: number;
  constraint_violations: ConstraintViolation[];
  resources: {
    assignment_id: string;
    resource_id: string;
    resource_type: string;
    resource_name: string | null;
    cost_usd: number | null;
    assigned_by: string;
  }[];
}

// ── Pools ─────────────────────────────────────────────────────────────────────

export const listPools   = (orgId?: string): Promise<Pool[]> =>
  http.get('/pools/', { params: orgId ? { org_id: orgId } : {} }).then(r => r.data);

export const createPool  = (body: PoolCreate): Promise<Pool> =>
  http.post('/pools/', body).then(r => r.data);

export const updatePool  = (poolId: string, body: Partial<PoolCreate>): Promise<Pool> =>
  http.patch(`/pools/${poolId}`, body).then(r => r.data);

export const deletePool  = (poolId: string): Promise<void> =>
  http.delete(`/pools/${poolId}`).then(() => undefined);

export const getChargeback = (orgId?: string): Promise<ChargebackEntry[]> =>
  http.get('/pools/chargeback', { params: orgId ? { org_id: orgId } : {} }).then(r => r.data);

// ── Rules ─────────────────────────────────────────────────────────────────────

export const listRules   = (poolId: string): Promise<PoolRule[]> =>
  http.get(`/pools/${poolId}/rules`).then(r => r.data);

export const createRule  = (poolId: string, body: RuleCreate): Promise<PoolRule> =>
  http.post(`/pools/${poolId}/rules`, body).then(r => r.data);

export const deleteRule  = (poolId: string, ruleId: string): Promise<void> =>
  http.delete(`/pools/${poolId}/rules/${ruleId}`).then(() => undefined);

// ── Assignments ───────────────────────────────────────────────────────────────

export const listAssignments  = (poolId: string): Promise<PoolAssignment[]> =>
  http.get(`/pools/${poolId}/assignments`).then(r => r.data);

export const assignResource   = (poolId: string, body: AssignmentCreate): Promise<PoolAssignment> =>
  http.post(`/pools/${poolId}/assignments`, body).then(r => r.data);

export const removeAssignment = (poolId: string, assignmentId: string): Promise<void> =>
  http.delete(`/pools/${poolId}/assignments/${assignmentId}`).then(() => undefined);

export interface SyncResult {
  newly_assigned: number;
  scanned: number;
  message?: string;
}

export const syncPoolResources = (poolId: string): Promise<SyncResult> =>
  http.post(`/pools/${poolId}/sync-resources`).then(r => r.data);
