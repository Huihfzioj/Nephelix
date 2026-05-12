import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface Schedule {
  id: string;
  account_id: string;
  name: string;
  start_time: string | null;
  stop_time: string | null;
  days_of_week: number[];
  timezone: string;
  enabled: boolean;
  resource_tag_key: string | null;
  resource_tag_val: string | null;
  created_at: string;
}

export interface ScheduleCreate {
  name: string;
  start_time?: string;
  stop_time?: string;
  days_of_week?: number[];
  timezone?: string;
  resource_tag_key?: string;
  resource_tag_val?: string;
}

export const listSchedules   = (accountId: string): Promise<Schedule[]> =>
  http.get(`/schedules/accounts/${accountId}`).then(r => r.data);

export const createSchedule  = (accountId: string, body: ScheduleCreate): Promise<Schedule> =>
  http.post(`/schedules/accounts/${accountId}`, body).then(r => r.data);

export const updateSchedule  = (scheduleId: string, body: Partial<ScheduleCreate & { enabled: boolean }>): Promise<Schedule> =>
  http.patch(`/schedules/${scheduleId}`, body).then(r => r.data);

export const deleteSchedule  = (scheduleId: string): Promise<void> =>
  http.delete(`/schedules/${scheduleId}`).then(() => undefined);

export const executeSchedule = (scheduleId: string): Promise<{ action: string }> =>
  http.post(`/schedules/${scheduleId}/execute`).then(r => r.data);
