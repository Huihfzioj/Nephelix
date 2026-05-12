import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface Notification {
  id: string;
  type: 'count_alert_fired' | 'anomaly_detected' | 'recommendation_pending';
  title: string;
  message: string;
  severity: 'info' | 'warning' | 'error';
  fired_at: string;
  meta?: { request_id?: string; policy_id?: string };
}

export const listNotifications = (): Promise<Notification[]> =>
  http.get('/notifications').then(r => r.data);

export interface AlertDestinationOption {
  id: string;
  account_id: string;
  type: 'email' | 'webhook';
  destination: string;
  events: string[];
}

export const listMyDestinations = (): Promise<AlertDestinationOption[]> =>
  http.get('/alerts/my-destinations').then(r => r.data);
