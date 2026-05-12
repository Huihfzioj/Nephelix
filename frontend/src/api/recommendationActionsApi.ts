import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export type RecActionStatus = 'pending' | 'approved' | 'dismissed' | 'snoozed';

export interface RecAction {
  id:                    string;
  cloud_account_id:      string;
  recommendation_type:   string;
  resource_id:           string | null;
  resource_type:         string | null;
  title:                 string;
  description:           string | null;
  potential_savings_usd: number | null;
  status:                RecActionStatus;
  snooze_until:          string | null;
  reviewed_by:           string | null;
  reviewed_at:           string | null;
  created_at:            string;
  updated_at:            string;
}

export interface RecActionUpdate {
  status:        RecActionStatus;
  snooze_until?: string;
  notes?:        string;
}

export const listRecActions = (params?: {
  account_id?: string;
  status?: RecActionStatus;
  rec_type?: string;
}): Promise<RecAction[]> =>
  http.get('/recommendation-actions', { params }).then(r => r.data);

export const updateRecAction = (actionId: string, body: RecActionUpdate): Promise<RecAction> =>
  http.patch(`/recommendation-actions/${actionId}`, body).then(r => r.data);
