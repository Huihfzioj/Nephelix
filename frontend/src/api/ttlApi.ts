import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface TTLPolicy {
  id: string;
  account_id: string;
  name: string;
  resource_type: string;
  max_age_hours: number;
  action: string;
  tag_filter_key: string | null;
  tag_filter_val: string | null;
  enabled: boolean;
  created_at: string;
}

export interface TTLPolicyCreate {
  name: string;
  resource_type: string;
  max_age_hours: number;
  action: string;
  tag_filter_key?: string | null;
  tag_filter_val?: string | null;
  enabled: boolean;
}

export const listPolicies      = (accountId: string): Promise<TTLPolicy[]> =>
  http.get(`/ttl/accounts/${accountId}/policies`).then(r => r.data);

export const createPolicy      = (accountId: string, body: TTLPolicyCreate): Promise<TTLPolicy> =>
  http.post(`/ttl/accounts/${accountId}/policies`, body).then(r => r.data);

export const updatePolicy      = (accountId: string, policyId: string, body: TTLPolicyCreate): Promise<TTLPolicy> =>
  http.put(`/ttl/accounts/${accountId}/policies/${policyId}`, body).then(r => r.data);

export const deletePolicy      = (accountId: string, policyId: string): Promise<void> =>
  http.delete(`/ttl/accounts/${accountId}/policies/${policyId}`).then(r => r.data);
