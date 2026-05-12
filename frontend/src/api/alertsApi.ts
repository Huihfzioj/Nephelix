import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export type AlertType = 'email' | 'webhook';
export type AlertEvent = 'budget_exceeded' | 'anomaly_detected' | 'orphan_found';

export interface AlertDestination {
  id: string;
  account_id: string;
  type: AlertType;
  destination: string;
  events: AlertEvent[];
  enabled: boolean;
  created_at: string;
}

export const listAlerts   = (accountId: string): Promise<AlertDestination[]> =>
  http.get(`/alerts/accounts/${accountId}`).then(r => r.data);

export const createAlert  = (accountId: string, body: {
  type: AlertType;
  destination: string;
  events: AlertEvent[];
}): Promise<AlertDestination> =>
  http.post(`/alerts/accounts/${accountId}`, body).then(r => r.data);

export const toggleAlert  = (destId: string): Promise<AlertDestination> =>
  http.post(`/alerts/${destId}/toggle`).then(r => r.data);

export const deleteAlert  = (destId: string): Promise<void> =>
  http.delete(`/alerts/${destId}`).then(() => undefined);
