import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface DailyCost   { date: string; cost_usd: number }
export interface ServiceCost { service: string; cost_usd: number; percentage: number }

export interface AnomalyDay {
  date: string;
  cost_usd: number;
  z_score: number;   // positive = spike, negative = unexpected drop
}

export interface CostComparison {
  current_period_usd: number;
  previous_period_usd: number;
  change_pct: number;
  trend: 'up' | 'down' | 'flat';
}

export interface OrphanedResource {
  resource_id: string;
  resource_type: string;
  name: string;
  region: string;
  estimated_monthly_cost_usd: number;
  reason: string;
  details: Record<string, unknown>;
}

export interface TagCoverage {
  total_resources: number;
  tagged_resources: number;
  coverage_pct: number;
  untagged_sample: string[];
}

export interface CostSummary {
  period_start: string;
  period_end: string;
  total_cost_usd: number;
  by_service: ServiceCost[];
  by_region: Record<string, number>;
  daily_costs: DailyCost[];
}

export interface CostRecommendation {
  type: string;
  title: string;
  service: string;
  current_monthly_cost_usd: number;
  estimated_savings_usd: number;
  confidence: string;
  action: string;
  details: Record<string, unknown>;
}

export interface CostForecast {
  period: string;
  predicted_cost_usd: number;
  trend: string;
  trend_pct: number;
  confidence_low_usd: number;
  confidence_high_usd: number;
}

export interface FinOpsReport {
  cloud_account_id: string;
  cloud_type: string;
  account_identifier: string;
  summary: CostSummary;
  recommendations: CostRecommendation[];
  anomaly_days: AnomalyDay[];
  orphaned_resources: OrphanedResource[];
  tag_coverage: TagCoverage | null;
  comparison: CostComparison | null;
  forecast: CostForecast | null;
  budget_usd: number | null;
  generated_at: string;
  error: string | null;
}

export const getOrgAccountReport = (orgId: string, accountId: string): Promise<FinOpsReport> =>
  http.post(`/costs/orgs/${orgId}/accounts/${accountId}/report`).then(r => r.data);

export const getPersonalAccountReport = (accountId: string): Promise<FinOpsReport> =>
  http.post(`/costs/accounts/${accountId}/report`).then(r => r.data);

export const setPersonalAccountBudget = (accountId: string, budgetUsd: number | null) =>
  http.patch(`/costs/accounts/${accountId}/budget`, { monthly_budget_usd: budgetUsd }).then(r => r.data);

export const setOrgAccountBudget = (orgId: string, accountId: string, budgetUsd: number | null) =>
  http.patch(`/costs/orgs/${orgId}/accounts/${accountId}/budget`, { monthly_budget_usd: budgetUsd }).then(r => r.data);
