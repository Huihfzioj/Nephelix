import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface UnitMetric {
  id:           string;
  pool_id:      string;
  name:         string;
  value:        number;
  period_month: string;
  created_at:   string;
}

export interface UnitMetricCreate {
  name:         string;
  value:        number;
  period_month: string;
}

export interface UnitEconomicsEntry {
  name:              string;
  period_month:      string;
  metric_value:      number;
  pool_cost_usd:     number;
  cost_per_unit_usd: number;
}

export const listUnitMetrics = (poolId: string): Promise<UnitMetric[]> =>
  http.get(`/pools/${poolId}/unit-metrics`).then(r => r.data);

export const upsertUnitMetric = (poolId: string, body: UnitMetricCreate): Promise<UnitMetric> =>
  http.post(`/pools/${poolId}/unit-metrics`, body).then(r => r.data);

export const deleteUnitMetric = (poolId: string, metricId: string): Promise<void> =>
  http.delete(`/pools/${poolId}/unit-metrics/${metricId}`).then(() => undefined);

export const getUnitEconomics = (poolId: string): Promise<UnitEconomicsEntry[]> =>
  http.get(`/pools/${poolId}/unit-economics`).then(r => r.data);
