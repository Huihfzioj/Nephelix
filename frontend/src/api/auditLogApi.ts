import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface AuditLogEntry {
  id:           string;
  performed_by: string;
  action_type:  string;
  entity_type:  string;
  entity_id:    string | null;
  details:      Record<string, unknown> | null;
  created_at:   string;
}

export const listAuditLog = (params?: {
  entity_type?:  string;
  action_type?:  string;
  performed_by?: string;
  limit?:        number;
}): Promise<AuditLogEntry[]> =>
  http.get('/audit-log', { params }).then(r => r.data);
