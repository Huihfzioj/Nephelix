import axios from 'axios';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';
const http = axios.create({ baseURL: BASE });
http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

export interface ShareableResource {
  id:               string;
  cloud_account_id: string;
  resource_id:      string;
  resource_type:    string;
  name:             string;
  description:      string | null;
  created_at:       string;
}

export interface ShareableResourceCreate {
  cloud_account_id: string;
  resource_id:      string;
  resource_type:    string;
  name:             string;
  description?:     string;
}

export interface Booking {
  id:                    string;
  shareable_resource_id: string;
  booked_by_user_id:     string;
  title:                 string;
  notes:                 string | null;
  start_time:            string;
  end_time:              string;
  status:                string;
  created_at:            string;
}

export interface BookingCreate {
  title:      string;
  notes?:     string;
  start_time: string;  // ISO datetime
  end_time:   string;
}

export const listShareableResources = (cloudAccountId?: string): Promise<ShareableResource[]> =>
  http.get('/bookings/resources', { params: cloudAccountId ? { cloud_account_id: cloudAccountId } : {} }).then(r => r.data);

export const createShareableResource = (body: ShareableResourceCreate): Promise<ShareableResource> =>
  http.post('/bookings/resources', body).then(r => r.data);

export const deleteShareableResource = (resourceId: string): Promise<void> =>
  http.delete(`/bookings/resources/${resourceId}`).then(() => undefined);

export const listBookings = (resourceId: string): Promise<Booking[]> =>
  http.get(`/bookings/resources/${resourceId}/bookings`).then(r => r.data);

export const createBooking = (resourceId: string, body: BookingCreate): Promise<Booking> =>
  http.post(`/bookings/resources/${resourceId}/bookings`, body).then(r => r.data);

export const cancelBooking = (bookingId: string): Promise<void> =>
  http.delete(`/bookings/bookings/${bookingId}`).then(() => undefined);
