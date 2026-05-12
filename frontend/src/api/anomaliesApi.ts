import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export type AnomalyStatus = 'active' | 'snoozed' | 'false_positive' | 'resolved';

export interface Anomaly {
  id:                string;
  cloud_account_id:  string;
  detected_date:     string;
  actual_cost_usd:   number;
  expected_cost_usd: number;
  deviation_pct:     number;
  status:            AnomalyStatus;
  snooze_until:      string | null;
  notes:             string | null;
  created_at:        string;
  updated_at:        string;
}

export interface AnomalyStatusUpdate {
  status:       AnomalyStatus;
  snooze_until?: string;
  notes?:        string;
}

export const listAnomalies = (accountId: string, status?: AnomalyStatus): Promise<Anomaly[]> =>
  http.get(`/anomalies/accounts/${accountId}`, { params: status ? { status } : {} }).then(r => r.data);

export const updateAnomalyStatus = (anomalyId: string, body: AnomalyStatusUpdate): Promise<Anomaly> =>
  http.patch(`/anomalies/${anomalyId}`, body).then(r => r.data);
