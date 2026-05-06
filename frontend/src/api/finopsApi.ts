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
  z_score: number;
}

export interface ServiceAnomaly {
  service: string;
  detected_date: string;
  actual_cost_usd: number;
  expected_cost_usd: number;
  deviation_pct: number;
  z_score: number;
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
  daily_by_service: Record<string, DailyCost[]>;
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

export interface PodCost {
  pod:                 string;
  namespace:           string;
  node:                string;
  workload_kind:       string;
  workload_name:       string;
  service:             string;
  cpu_cost_usd:        number;
  mem_cost_usd:        number;
  total_cost_usd:      number;
  cpu_requested_cores: number;
  cpu_used_cores:      number;
  mem_requested_gb:    number;
  mem_used_gb:         number;
  cpu_efficiency_pct:  number;
  mem_efficiency_pct:  number;
}

export interface NamespaceCost {
  namespace:      string;
  total_cost_usd: number;
  cpu_cost_usd:   number;
  mem_cost_usd:   number;
  pod_count:      number;
}

export interface NodeCost {
  node:            string;
  instance_type:   string;
  region:          string;
  zone:            string;
  cpu_cores:       number;
  mem_gb:          number;
  total_cost_usd:  number;
  cpu_hourly_cost: number;
  mem_hourly_cost: number;
}

export interface K8sRightSizingRec {
  pod:                   string;
  namespace:             string;
  workload:              string;
  issue:                 string;
  cpu_requested:         string;
  cpu_recommended:       string;
  mem_requested:         string;
  mem_recommended:       string;
  estimated_savings_usd: number;
}

export interface K8sSummary {
  cluster_name:    string;
  period_days:     number;
  total_cost_usd:  number;
  cpu_cost_usd:    number;
  mem_cost_usd:    number;
  node_count:      number;
  pod_count:       number;
  namespace_count: number;
  metrics_source:  string;
  by_namespace:    NamespaceCost[];
  by_node:         NodeCost[];
  top_pods:        PodCost[];
  right_sizing:    K8sRightSizingRec[];
}

export interface RightsizingRecommendation {
  resource_id:               string;
  resource_type:             string;  // "ec2" | "rds" | "azure_vm" | "gce"
  name:                      string;
  region:                    string;
  current_type:              string;
  recommended_type:          string;
  current_monthly_cost_usd:  number;
  estimated_monthly_cost_usd: number;
  estimated_savings_usd:     number;
  avg_cpu_pct:               number;
  avg_memory_pct:            number | null;
  confidence:                string;  // "high" | "medium"
  reason:                    string;
}

export interface RIUtilization {
  ri_id:                string;
  instance_type:        string;
  region:               string;
  utilization_pct:      number;
  unused_hours:         number;
  estimated_waste_usd:  number;
}

export interface RICoverage {
  covered_hours:      number;
  on_demand_hours:    number;
  coverage_pct:       number;
  on_demand_cost_usd: number;
}

export interface RIBreakevenAnalysis {
  instance_type:          string;
  region:                 string;
  on_demand_monthly_usd:  number;
  ri_monthly_usd:         number;
  savings_pct:            number;
  breakeven_months:       number;
  recommended_count:      number;
}

export interface SavingsPlanGap {
  current_commitment_usd:     number;
  recommended_commitment_usd: number;
  potential_savings_usd:      number;
  sp_type:                    string;
}

export interface GenerationUpgrade {
  current_type:           string;
  recommended_type:       string;
  instance_count:         number;
  current_monthly_usd:    number;
  recommended_monthly_usd: number;
  estimated_savings_usd:  number;
  reason:                 string;
}

export interface PaymentOptionDetail {
  payment_option:      string;   // "NO_UPFRONT" | "PARTIAL_UPFRONT" | "ALL_UPFRONT"
  term_years:          number;   // 1 | 3
  monthly_cost_usd:    number;
  upfront_cost_usd:    number;
  effective_hourly_usd: number;
  savings_pct:         number;
  breakeven_months:    number;
}

export interface OfferBreakdown {
  instance_type:         string;
  region:                string;
  on_demand_monthly_usd: number;
  recommended_count:     number;
  options:               PaymentOptionDetail[];
}

export interface RIExpiry {
  ri_id:             string;
  instance_type:     string;
  region:            string;
  instance_count:    number;
  end_date:          string;
  days_remaining:    number;
  monthly_cost_usd:  number;
}

export interface RISPAnalysis {
  ri_coverage:       RICoverage | null;
  ri_underutilized:  RIUtilization[];
  ri_breakeven:      RIBreakevenAnalysis[];
  savings_plan_gap:  SavingsPlanGap | null;
  generation_upgrades: GenerationUpgrade[];
  offer_breakdowns:  OfferBreakdown[];
  expiring_ris:      RIExpiry[];
}

export interface DuplicateObject {
  bucket: string;
  key: string;
  size_bytes: number;
  storage_class: string;
  last_modified: string;
}

export interface DuplicateGroup {
  etag: string;
  size_bytes: number;
  object_count: number;
  wasted_bytes: number;
  estimated_monthly_waste_usd: number;
  objects: DuplicateObject[];
}

export interface DuplicateAnalysis {
  total_duplicate_groups: number;
  total_wasted_bytes: number;
  estimated_monthly_waste_usd: number;
  top_groups: DuplicateGroup[];
}

export interface TrafficFlow {
  source_region: string;
  destination: string;
  transfer_type: 'egress_internet' | 'cross_region';
  cost_usd: number;
  usage_gb: number;
}

export interface TrafficAnalysis {
  total_egress_cost_usd: number;
  total_cross_region_cost_usd: number;
  top_flows: TrafficFlow[];
}

export interface GovernanceFinding {
  finding_type: string;  // "insecure_sg" | "insecure_nsg" | "insecure_firewall" | "inactive_iam"
  severity: 'high' | 'medium' | 'low';
  resource_id: string;
  resource_type: string;
  resource_name: string;
  region: string;
  description: string;
  recommendation: string;
  details: Record<string, unknown>;
}

export interface FinOpsReport {
  cloud_account_id:    string;
  cloud_type:          string;
  account_identifier:  string;
  summary:             CostSummary;
  recommendations:     CostRecommendation[];
  anomaly_days:        AnomalyDay[];
  service_anomalies:   ServiceAnomaly[];
  orphaned_resources:  OrphanedResource[];
  tag_coverage:        TagCoverage | null;
  comparison:          CostComparison | null;
  forecast:            CostForecast | null;
  budget_usd:          number | null;
  k8s_summary:         K8sSummary | null;
  rightsizing:         RightsizingRecommendation[];
  risp_analysis:       RISPAnalysis | null;
  governance_findings: GovernanceFinding[];
  duplicate_analysis:  DuplicateAnalysis | null;
  traffic_analysis:    TrafficAnalysis | null;
  generated_at:        string;
  error:               string | null;
}

export const getOrgAccountReport = (orgId: string, accountId: string): Promise<FinOpsReport> =>
  http.post(`/costs/orgs/${orgId}/accounts/${accountId}/report`).then(r => r.data);

export const getPersonalAccountReport = (accountId: string): Promise<FinOpsReport> =>
  http.post(`/costs/accounts/${accountId}/report`).then(r => r.data);

export interface BudgetPatch {
  monthly_budget_usd?:  number | null;
  daily_budget_usd?:    number | null;
  alert_threshold_pct?: number | null;
}

export const setPersonalAccountBudget = (accountId: string, patch: BudgetPatch) =>
  http.patch(`/costs/accounts/${accountId}/budget`, patch).then(r => r.data);

export const setOrgAccountBudget = (orgId: string, accountId: string, patch: BudgetPatch) =>
  http.patch(`/costs/orgs/${orgId}/accounts/${accountId}/budget`, patch).then(r => r.data);

export interface TagCostEntry  { tag_value: string; cost_usd: number; percentage: number }
export interface TagCostBreakdown {
  tag_key: string; period_start: string; period_end: string;
  total_cost_usd: number; entries: TagCostEntry[]; untagged_cost_usd: number;
}

export interface AnomalyConfig {
  id?: string; account_id: string;
  threshold_pct: number; lookback_days: number; updated_at?: string;
}

export interface OrgCostSummaryItem {
  account_id: string; alias: string; cloud_type: string; status: string;
  last_report_cost_usd: number | null; last_report_period: string | null;
}
export interface OrgCostAggregate {
  org_id: string; total_cost_usd: number;
  by_cloud: Record<string, number>; accounts: OrgCostSummaryItem[];
}

export interface TTLViolation {
  resource_id: string; resource_type: string; name: string; region: string;
  age_hours: number; policy_name: string; action: string;
  estimated_monthly_cost_usd: number; details: Record<string, unknown>;
}

export const getTagAttribution = (accountId: string, tagKey: string): Promise<TagCostBreakdown> =>
  http.get(`/costs/accounts/${accountId}/tag-attribution`, { params: { tag_key: tagKey } }).then(r => r.data);

export const getOrgTagAttribution = (orgId: string, accountId: string, tagKey: string): Promise<TagCostBreakdown> =>
  http.get(`/costs/orgs/${orgId}/accounts/${accountId}/tag-attribution`, { params: { tag_key: tagKey } }).then(r => r.data);

export const getAnomalyConfig = (accountId: string): Promise<AnomalyConfig> =>
  http.get(`/costs/accounts/${accountId}/anomaly-config`).then(r => r.data);

export const setAnomalyConfig = (accountId: string, cfg: { threshold_pct: number; lookback_days: number }): Promise<AnomalyConfig> =>
  http.put(`/costs/accounts/${accountId}/anomaly-config`, cfg).then(r => r.data);

export const getOrgAggregate = (orgId: string): Promise<OrgCostAggregate> =>
  http.get(`/costs/orgs/${orgId}/aggregate`).then(r => r.data);

export const getTTLViolations = (accountId: string): Promise<TTLViolation[]> =>
  http.get(`/costs/accounts/${accountId}/ttl-violations`).then(r => r.data);
