import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface PoolRef {
  id: string;
  name: string;
  color: string;
}

export interface InventoryResource {
  id: string;
  assignment_ids: string[];
  pools: PoolRef[];
  resource_id: string;
  resource_type: string;
  resource_name: string;
  account_alias: string;
  cloud_type: string;
  assigned_by: string;
  cost_usd: number | null;
  tags: Record<string, string>;
  assigned_at: string | null;
}

export interface InventoryResponse {
  total: number;
  items: InventoryResource[];
}

export interface ViewFilter {
  field: string;
  operator: string;
  value: string;
}

export interface SavedView {
  id: string;
  name: string;
  description: string | null;
  filters: ViewFilter[];
  created_at: string;
}

export interface CountAlert {
  id: string;
  name: string;
  resource_type: string | null;
  cloud_type: string | null;
  pool_id: string | null;
  threshold: number;
  operator: string;
  destination: string;
  dest_type: string;
  enabled: boolean;
  last_count: number | null;
  last_checked: string | null;
  last_fired: string | null;
}

export const listResources = (params: {
  pool_id?: string;
  resource_type?: string;
  cloud_type?: string;
  search?: string;
  tag_key?: string;
  tag_op?: 'is' | 'is_not' | 'contains' | 'is_empty';
  tag_value?: string;
  limit?: number;
  offset?: number;
}): Promise<InventoryResponse> =>
  http.get('/inventory/resources', { params }).then(r => r.data);

export const bulkTagResources = (body: {
  assignment_ids: string[];
  tags: Record<string, string>;
  operation: 'add' | 'remove' | 'replace';
}): Promise<{ tagged: number; failed: number; details: { ok: string[]; failed: { id: string; error: string }[] } }> =>
  http.post('/inventory/resources/bulk-tag', body).then(r => r.data);

export const exportCsv = (params: {
  pool_id?: string;
  resource_type?: string;
  cloud_type?: string;
}): string => {
  const qs = new URLSearchParams();
  if (params.pool_id) qs.set('pool_id', params.pool_id);
  if (params.resource_type) qs.set('resource_type', params.resource_type);
  if (params.cloud_type) qs.set('cloud_type', params.cloud_type);
  // Return a URL for window.open / anchor download
  const base = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
  return `${base}/inventory/export?${qs.toString()}`;
};

export const listViews = (): Promise<SavedView[]> =>
  http.get('/inventory/views').then(r => r.data);

export const createView = (body: { name: string; description?: string; filters: ViewFilter[] }): Promise<SavedView> =>
  http.post('/inventory/views', body).then(r => r.data);

export const deleteView = (viewId: string): Promise<void> =>
  http.delete(`/inventory/views/${viewId}`).then(() => undefined);

export const listAlerts = (): Promise<CountAlert[]> =>
  http.get('/inventory/alerts').then(r => r.data);

export const createAlert = (body: {
  name: string;
  resource_type?: string;
  cloud_type?: string;
  pool_id?: string;
  threshold: number;
  operator?: string;
  destination: string;
  dest_type?: string;
}): Promise<CountAlert> =>
  http.post('/inventory/alerts', body).then(r => r.data);

export const deleteAlert = (alertId: string): Promise<void> =>
  http.delete(`/inventory/alerts/${alertId}`).then(() => undefined);

export const checkAlert = (alertId: string): Promise<{ count: number; threshold: number; triggered: boolean }> =>
  http.post(`/inventory/alerts/${alertId}/check`).then(r => r.data);
