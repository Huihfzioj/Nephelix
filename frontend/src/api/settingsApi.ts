import axios from 'axios';
import type { Organization, OrgMember, Credential, CloudAccount, OrgRole, CloudType, CredentialType } from '../types/settings';

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

const http = axios.create({ baseURL: BASE });

http.interceptors.request.use((cfg) => {
  const token = sessionStorage.getItem('nephelix_auth_token');
  if (token) cfg.headers['Authorization'] = `Bearer ${token}`;
  return cfg;
});

// ── Organizations ─────────────────────────────────────────────────────

export const listMyOrgs = (): Promise<Organization[]> =>
  http.get('/organizations/').then(r => r.data);

export const getOrg = (orgId: string): Promise<Organization> =>
  http.get(`/organizations/${orgId}`).then(r => r.data);

export const createOrg = (name: string, slug: string): Promise<Organization> =>
  http.post('/organizations/', { name, slug }).then(r => r.data);

export const listMembers = (orgId: string): Promise<OrgMember[]> =>
  http.get(`/organizations/${orgId}/members`).then(r => r.data);

export const inviteMember = (orgId: string, email: string, role: OrgRole): Promise<void> =>
  http.post(`/organizations/${orgId}/members`, { email, role }).then(() => undefined);

export const removeMember = (orgId: string, targetUserId: string): Promise<void> =>
  http.delete(`/organizations/${orgId}/members/${targetUserId}`).then(() => undefined);

export const changeMemberRole = (orgId: string, targetUserId: string, role: OrgRole): Promise<void> =>
  http.patch(`/organizations/${orgId}/members/${targetUserId}/role`, null, { params: { role } }).then(() => undefined);

// ── Credentials — org ─────────────────────────────────────────────────

export const listOrgCredentials = (orgId: string): Promise<Credential[]> =>
  http.get(`/credentials/orgs/${orgId}`).then(r => r.data);

export const createOrgCredential = (orgId: string, name: string, value: string, credentialType: CredentialType): Promise<void> =>
  http.post(`/credentials/orgs/${orgId}`, { name, value, credential_type: credentialType }).then(() => undefined);

export const deleteOrgCredential = (orgId: string, name: string): Promise<void> =>
  http.delete(`/credentials/orgs/${orgId}/${name}`).then(() => undefined);

export const rotateOrgCredential = (orgId: string, name: string, newValue: string): Promise<void> =>
  http.post(`/credentials/orgs/${orgId}/${name}/rotate`, { new_value: newValue }).then(() => undefined);

// ── Credentials — personal ────────────────────────────────────────────

export const listPersonalCredentials = (): Promise<Credential[]> =>
  http.get('/credentials/personal').then(r => r.data);

export const createPersonalCredential = (name: string, value: string, credentialType: CredentialType): Promise<void> =>
  http.post('/credentials/personal', { name, value, credential_type: credentialType }).then(() => undefined);

export const deletePersonalCredential = (name: string): Promise<void> =>
  http.delete(`/credentials/personal/${name}`).then(() => undefined);

// ── Cloud accounts — org ──────────────────────────────────────────────

export const listOrgCloudAccounts = (orgId: string): Promise<CloudAccount[]> =>
  http.get(`/costs/orgs/${orgId}/accounts`).then(r => r.data);

export const createOrgCloudAccount = (orgId: string, payload: CloudAccountPayload): Promise<CloudAccount> =>
  http.post(`/costs/orgs/${orgId}/accounts`, payload).then(r => r.data);

export const validateOrgCloudAccount = (orgId: string, accountId: string): Promise<CloudAccount> =>
  http.post(`/costs/orgs/${orgId}/accounts/${accountId}/validate`).then(r => r.data);

export const deleteOrgCloudAccount = (orgId: string, accountId: string): Promise<void> =>
  http.delete(`/costs/orgs/${orgId}/accounts/${accountId}`).then(() => undefined);

// ── Cloud accounts — personal ─────────────────────────────────────────

export const listPersonalCloudAccounts = (): Promise<CloudAccount[]> =>
  http.get('/costs/accounts').then(r => r.data);

export const createPersonalCloudAccount = (payload: CloudAccountPayload): Promise<CloudAccount> =>
  http.post('/costs/accounts', payload).then(r => r.data);

export const validatePersonalCloudAccount = (accountId: string): Promise<CloudAccount> =>
  http.post(`/costs/accounts/${accountId}/validate`).then(r => r.data);

export const deletePersonalCloudAccount = (accountId: string): Promise<void> =>
  http.delete(`/costs/accounts/${accountId}`).then(() => undefined);

// ── Payload types ─────────────────────────────────────────────────────

export interface CloudAccountPayload {
  alias: string;
  cloud_type: CloudType;
  aws?: { access_key_id: string; secret_access_key: string };
  azure?: { client_id: string; client_secret: string; tenant_id: string; subscription_id: string };
  gcp?: { service_account_json: string; project_id: string };
}
