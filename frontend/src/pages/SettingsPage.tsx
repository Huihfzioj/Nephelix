import React, { useEffect, useState, useCallback } from 'react';
import {
  Building2, KeyRound, Cloud, Plus, Trash2, RefreshCw,
  CheckCircle, XCircle, Clock, Users, UserPlus, ShieldCheck,
  Eye, EyeOff,
} from 'lucide-react';
import type {
  Organization, OrgMember, Credential, CloudAccount,
  OrgRole, CloudType, CredentialType,
} from '../types/settings';
import * as api from '../api/settingsApi';

// ── Helpers ───────────────────────────────────────────────────────────────────

function errMsg(e: unknown): string {
  if (axios.isAxiosError(e)) return e.response?.data?.detail ?? e.message;
  return String(e);
}

import axios from 'axios';

const CLOUD_LABELS: Record<CloudType, string> = { aws: 'AWS', azure: 'Azure', gcp: 'GCP' };

const CLOUD_COLORS: Record<CloudType, string> = {
  aws: 'bg-warning-100 text-warning-800',
  azure: 'bg-primary-100 text-primary-800',
  gcp: 'bg-success-100 text-success-800',
};

const STATUS_ICON: Record<string, React.ReactNode> = {
  active:  <CheckCircle className="w-4 h-4 text-success-500" />,
  invalid: <XCircle    className="w-4 h-4 text-danger-500"  />,
  pending: <Clock      className="w-4 h-4 text-warning-500" />,
};

const CRED_TYPES: CredentialType[] = [
  'github_token', 'aws_access_key', 'azure_service_principal',
  'gcp_service_account', 'docker_registry', 'ssh_private_key', 'generic',
];

function useAsync<T>(fn: () => Promise<T>, deps: React.DependencyList) {
  const [data, setData]       = useState<T | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError]     = useState<string | null>(null);

  const run = useCallback(async () => {
    setLoading(true); setError(null);
    try { setData(await fn()); }
    catch (e) { setError(errMsg(e)); }
    finally { setLoading(false); }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => { run(); }, [run]);
  return { data, loading, error, refresh: run };
}

// ── Shared UI pieces ──────────────────────────────────────────────────────────

const ScopeToggle: React.FC<{
  scope: 'org' | 'personal';
  onChange: (s: 'org' | 'personal') => void;
  orgName?: string;
}> = ({ scope, onChange, orgName }) => (
  <div className="flex gap-1 bg-gray-100 rounded-lg p-1 w-fit">
    {(['org', 'personal'] as const).map(s => (
      <button
        key={s}
        onClick={() => onChange(s)}
        className={`px-4 py-1.5 rounded-md text-sm font-medium transition-all ${
          scope === s ? 'bg-white shadow text-gray-900' : 'text-gray-500 hover:text-gray-700'
        }`}
      >
        {s === 'org' ? (orgName ?? 'Organization') : 'Personal'}
      </button>
    ))}
  </div>
);

const NoOrgNotice: React.FC = () => (
  <div className="flex flex-col items-center py-14 text-center">
    <Building2 className="w-10 h-10 text-gray-300 mb-3" />
    <p className="text-gray-500 font-medium">No organization selected</p>
    <p className="text-sm text-gray-400 mt-1">
      Create or join an organization in the <strong>Organization</strong> tab first.
    </p>
  </div>
);

// ── Organization tab ──────────────────────────────────────────────────────────

const OrgTab: React.FC<{ onOrgChange: (org: Organization | null) => void }> = ({ onOrgChange }) => {
  const [selectedOrg, setSelectedOrg] = useState<Organization | null>(null);
  const [members, setMembers]         = useState<OrgMember[]>([]);

  const { data: orgs, loading: orgsLoading, error: orgsError, refresh: refreshOrgs } =
    useAsync(() => api.listMyOrgs(), []);

  const [createForm, setCreateForm] = useState({ name: '', slug: '' });
  const [inviteForm, setInviteForm] = useState({ email: '', role: 'member' as OrgRole });
  const [saving, setSaving]         = useState(false);
  const [formError, setFormError]   = useState<string | null>(null);

  useEffect(() => {
    if (orgs && orgs.length > 0 && !selectedOrg) {
      const stored = sessionStorage.getItem('nephelix_org_id');
      const found  = stored ? orgs.find(o => o.id === stored) : null;
      const org    = found ?? orgs[0];
      setSelectedOrg(org);
      onOrgChange(org);
    }
  }, [orgs, selectedOrg, onOrgChange]);

  useEffect(() => {
    if (!selectedOrg) return;
    api.listMembers(selectedOrg.id).then(setMembers).catch(() => setMembers([]));
  }, [selectedOrg]);

  const handleCreateOrg = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true); setFormError(null);
    try {
      const org = await api.createOrg(createForm.name, createForm.slug);
      sessionStorage.setItem('nephelix_org_id', org.id);
      setSelectedOrg(org);
      onOrgChange(org);
      refreshOrgs();
      setCreateForm({ name: '', slug: '' });
    } catch (err) { setFormError(errMsg(err)); }
    finally { setSaving(false); }
  };

  const handleInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedOrg) return;
    setSaving(true); setFormError(null);
    try {
      await api.inviteMember(selectedOrg.id, inviteForm.email, inviteForm.role);
      const updated = await api.listMembers(selectedOrg.id);
      setMembers(updated);
      setInviteForm({ email: '', role: 'member' });
    } catch (err) { setFormError(errMsg(err)); }
    finally { setSaving(false); }
  };

  const handleRemoveMember = async (userId: string) => {
    if (!selectedOrg) return;
    if (!window.confirm('Remove this member?')) return;
    try {
      await api.removeMember(selectedOrg.id, userId);
      setMembers(m => m.filter(x => x.user_id !== userId));
    } catch (err) { alert(errMsg(err)); }
  };

  const handleRoleChange = async (userId: string, role: OrgRole) => {
    if (!selectedOrg) return;
    try {
      await api.changeMemberRole(selectedOrg.id, userId, role);
      setMembers(m => m.map(x => x.user_id === userId ? { ...x, role } : x));
    } catch (err) { alert(errMsg(err)); }
  };

  if (orgsLoading) return <div className="py-10 text-center text-gray-400">Loading…</div>;

  return (
    <div className="space-y-8 animate-fadeIn">
      {/* Org selector row */}
      {orgs && orgs.length > 1 && (
        <div className="flex gap-2 flex-wrap">
          {orgs.map(o => (
            <button
              key={o.id}
              onClick={() => { setSelectedOrg(o); onOrgChange(o); sessionStorage.setItem('nephelix_org_id', o.id); }}
              className={`px-4 py-1.5 rounded-full text-sm font-medium border transition-all ${
                selectedOrg?.id === o.id
                  ? 'bg-primary-600 text-white border-primary-600'
                  : 'border-gray-300 text-gray-600 hover:border-primary-400'
              }`}
            >
              {o.name}
            </button>
          ))}
        </div>
      )}


      {/* Current org card */}
      {selectedOrg ? (
        <div className="card-base space-y-6">
          <div className="flex items-start justify-between">
            <div>
              <h3 className="text-lg font-semibold text-gray-900 flex items-center gap-2">
                <Building2 className="w-5 h-5 text-primary-500" />
                {selectedOrg.name}
              </h3>
              <p className="text-sm text-gray-400 mt-0.5">slug: {selectedOrg.slug}</p>
            </div>
            {selectedOrg.vault_name && (
              <span className="badge-success flex items-center gap-1">
                <ShieldCheck className="w-3.5 h-3.5" /> Vault provisioned
              </span>
            )}
          </div>

          {/* Members */}
          <div>
            <h4 className="text-sm font-semibold text-gray-700 mb-3 flex items-center gap-2">
              <Users className="w-4 h-4" /> Members
            </h4>
            <div className="divide-y divide-gray-100 rounded-lg border border-gray-100 overflow-hidden">
              {members.map(m => (
                <div key={m.user_id} className="flex items-center justify-between px-4 py-3 hover:bg-gray-50">
                  <div>
                    <p className="text-sm font-medium text-gray-900">{m.email}</p>
                    <p className="text-xs text-gray-400">
                      {new Date(m.joined_at).toLocaleDateString()}
                    </p>
                  </div>
                  <div className="flex items-center gap-3">
                    <select
                      value={m.role}
                      onChange={e => handleRoleChange(m.user_id, e.target.value as OrgRole)}
                      className="text-xs border border-gray-200 rounded px-2 py-1 bg-white"
                    >
                      <option value="admin">Admin</option>
                      <option value="member">Member</option>
                    </select>
                    <button
                      onClick={() => handleRemoveMember(m.user_id)}
                      className="text-gray-300 hover:text-danger-500 transition-colors"
                      title="Remove member"
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                  </div>
                </div>
              ))}
              {members.length === 0 && (
                <p className="text-sm text-gray-400 px-4 py-3">No members yet.</p>
              )}
            </div>
          </div>

          {/* Invite */}
          <form onSubmit={handleInvite} className="space-y-3 pt-2 border-t border-gray-100">
            <h4 className="text-sm font-semibold text-gray-700 flex items-center gap-2">
              <UserPlus className="w-4 h-4" /> Invite member
            </h4>
            {formError && <p className="form-error">{formError}</p>}
            <div className="flex gap-2">
              <input
                className="input-base flex-1"
                placeholder="colleague@example.com"
                type="email"
                value={inviteForm.email}
                onChange={e => setInviteForm(f => ({ ...f, email: e.target.value }))}
                required
              />
              <select
                className="input-base w-32"
                value={inviteForm.role}
                onChange={e => setInviteForm(f => ({ ...f, role: e.target.value as OrgRole }))}
              >
                <option value="member">Member</option>
                <option value="admin">Admin</option>
              </select>
              <button type="submit" disabled={saving} className="button-primary whitespace-nowrap">
                {saving ? '…' : 'Invite'}
              </button>
            </div>
          </form>
        </div>
      ) : (
        /* Create org form */
        <div className="card-base max-w-md">
          <h3 className="text-lg font-semibold text-gray-900 mb-1">Create an organization</h3>
          <p className="text-sm text-gray-500 mb-5">
            Organizations share credentials, cloud accounts, and deployment policies.
          </p>
          {formError && <p className="alert alert-error mb-3">{formError}</p>}
          <form onSubmit={handleCreateOrg} className="space-y-4">
            <div className="form-group">
              <label className="form-label">Name</label>
              <input
                className="input-base w-full"
                placeholder="Acme Inc."
                value={createForm.name}
                onChange={e => setCreateForm(f => ({
                  ...f,
                  name: e.target.value,
                  slug: e.target.value.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, ''),
                }))}
                required
              />
            </div>
            <div className="form-group">
              <label className="form-label">Slug</label>
              <input
                className="input-base w-full font-mono text-sm"
                placeholder="acme-inc"
                value={createForm.slug}
                onChange={e => setCreateForm(f => ({ ...f, slug: e.target.value }))}
                pattern="^[a-z0-9\-]{2,64}$"
                required
              />
              <p className="text-xs text-gray-400 mt-1">Lowercase letters, numbers, hyphens only.</p>
            </div>
            <button type="submit" disabled={saving} className="button-primary w-full">
              {saving ? 'Creating…' : 'Create organization'}
            </button>
          </form>
        </div>
      )}
    </div>
  );
};

// ── Credentials tab ───────────────────────────────────────────────────────────

const CredentialsTab: React.FC<{ org: Organization | null }> = ({ org }) => {
  const [scope, setScope]       = useState<'org' | 'personal'>('personal');
  const [creds, setCreds]       = useState<Credential[]>([]);
  const [loading, setLoading]   = useState(false);
  const [showAdd, setShowAdd]   = useState(false);
  const [showVal, setShowVal]   = useState<Record<string, boolean>>({});

  const [form, setForm] = useState({ name: '', value: '', credential_type: 'generic' as CredentialType });
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (scope === 'org' && !org) return;
    setLoading(true);
    try {
      const data = scope === 'org'
        ? await api.listOrgCredentials(org!.id)
        : await api.listPersonalCredentials();
      setCreds(data);
    } catch { setCreds([]); }
    finally { setLoading(false); }
  }, [scope, org]);

  useEffect(() => { load(); }, [load]);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true); setFormError(null);
    try {
      if (scope === 'org') {
        await api.createOrgCredential(org!.id, form.name, form.value, form.credential_type);
      } else {
        await api.createPersonalCredential(form.name, form.value, form.credential_type);
      }
      setShowAdd(false);
      setForm({ name: '', value: '', credential_type: 'generic' });
      load();
    } catch (err) { setFormError(errMsg(err)); }
    finally { setSaving(false); }
  };

  const handleDelete = async (name: string) => {
    if (!window.confirm(`Delete credential "${name}"?`)) return;
    try {
      if (scope === 'org') await api.deleteOrgCredential(org!.id, name);
      else await api.deletePersonalCredential(name);
      setCreds(c => c.filter(x => x.name !== name));
    } catch (err) { alert(errMsg(err)); }
  };

  return (
    <div className="space-y-5 animate-fadeIn">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <ScopeToggle scope={scope} onChange={setScope} orgName={org?.name} />
        <button
          onClick={() => setShowAdd(true)}
          disabled={scope === 'org' && !org}
          className="button-primary flex items-center gap-2"
        >
          <Plus className="w-4 h-4" /> Add credential
        </button>
      </div>

      {scope === 'org' && !org ? <NoOrgNotice /> : (
        <>
          {loading && <p className="text-sm text-gray-400 py-4">Loading…</p>}

          {!loading && creds.length === 0 && (
            <div className="text-center py-14">
              <KeyRound className="w-10 h-10 text-gray-200 mx-auto mb-3" />
              <p className="text-sm text-gray-400">No credentials yet.</p>
            </div>
          )}

          {creds.length > 0 && (
            <div className="card-base p-0 overflow-hidden">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-gray-100">
                    <th className="table-header">Name</th>
                    <th className="table-header">Type</th>
                    <th className="table-header hidden sm:table-cell">Added</th>
                    <th className="table-header w-10" />
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-50">
                  {creds.map(c => (
                    <tr key={c.name} className="table-row-hover">
                      <td className="table-cell font-mono font-medium text-gray-900">{c.name}</td>
                      <td className="table-cell">
                        <span className="badge-primary text-xs">{c.credential_type}</span>
                      </td>
                      <td className="table-cell hidden sm:table-cell text-gray-400">
                        {c.created_on ? new Date(c.created_on).toLocaleDateString() : '—'}
                      </td>
                      <td className="table-cell text-right">
                        <button
                          onClick={() => handleDelete(c.name)}
                          className="text-gray-300 hover:text-danger-500 transition-colors"
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      {/* Add credential modal */}
      {showAdd && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
          <div className="bg-white rounded-xl shadow-2xl w-full max-w-md mx-4 animate-slideInUp">
            <div className="px-6 py-4 border-b border-gray-100 flex items-center justify-between">
              <h3 className="font-semibold text-gray-900">Add credential</h3>
              <button onClick={() => setShowAdd(false)} className="text-gray-400 hover:text-gray-600">✕</button>
            </div>
            <form onSubmit={handleAdd} className="px-6 py-4 space-y-4">
              {formError && <p className="alert alert-error">{formError}</p>}
              <div className="form-group">
                <label className="form-label">Name <span className="text-gray-400 text-xs">(slug)</span></label>
                <input
                  className="input-base w-full"
                  placeholder="prod-github-token"
                  value={form.name}
                  onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
                  pattern="^[a-z0-9\-]{3,64}$"
                  required
                />
              </div>
              <div className="form-group">
                <label className="form-label">Type</label>
                <select
                  className="input-base w-full"
                  value={form.credential_type}
                  onChange={e => setForm(f => ({ ...f, credential_type: e.target.value as CredentialType }))}
                >
                  {CRED_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              <div className="form-group">
                <label className="form-label">Secret value</label>
                <div className="relative">
                  <input
                    className="input-base w-full pr-10"
                    type={showVal['add'] ? 'text' : 'password'}
                    placeholder="Paste your secret here"
                    value={form.value}
                    onChange={e => setForm(f => ({ ...f, value: e.target.value }))}
                    required
                  />
                  <button
                    type="button"
                    onClick={() => setShowVal(v => ({ ...v, add: !v['add'] }))}
                    className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600"
                  >
                    {showVal['add'] ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                  </button>
                </div>
              </div>
              <div className="flex justify-end gap-2 pt-2">
                <button type="button" onClick={() => setShowAdd(false)} className="button-secondary">Cancel</button>
                <button type="submit" disabled={saving} className="button-primary">
                  {saving ? 'Saving…' : 'Save to vault'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
};

// ── Cloud Accounts tab ────────────────────────────────────────────────────────

const CLOUD_FIELDS: Record<CloudType, { key: string; label: string; placeholder?: string; multiline?: boolean }[]> = {
  aws: [
    { key: 'access_key_id',     label: 'Access Key ID',     placeholder: 'AKIAIOSFODNN7EXAMPLE' },
    { key: 'secret_access_key', label: 'Secret Access Key', placeholder: '••••••••••••••••••••••' },
  ],
  azure: [
    { key: 'client_id',       label: 'Client ID (App ID)',  placeholder: 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx' },
    { key: 'client_secret',   label: 'Client Secret',       placeholder: '••••••••••••••••••••••' },
    { key: 'tenant_id',       label: 'Tenant ID',           placeholder: 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx' },
    { key: 'subscription_id', label: 'Subscription ID',     placeholder: 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx' },
  ],
  gcp: [
    { key: 'project_id',          label: 'Project ID',         placeholder: 'my-gcp-project-123' },
    { key: 'service_account_json', label: 'Service Account JSON', multiline: true },
  ],
};

const CloudAccountsTab: React.FC<{ org: Organization | null }> = ({ org }) => {
  const [scope, setScope]         = useState<'org' | 'personal'>('personal');
  const [accounts, setAccounts]   = useState<CloudAccount[]>([]);
  const [loading, setLoading]     = useState(false);
  const [showAdd, setShowAdd]     = useState(false);
  const [validating, setValidating] = useState<string | null>(null);

  const [form, setForm] = useState<{
    alias: string; cloud_type: CloudType; fields: Record<string, string>
  }>({ alias: '', cloud_type: 'aws', fields: {} });
  const [saving, setSaving]   = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (scope === 'org' && !org) return;
    setLoading(true);
    try {
      const data = scope === 'org'
        ? await api.listOrgCloudAccounts(org!.id)
        : await api.listPersonalCloudAccounts();
      setAccounts(data);
    } catch { setAccounts([]); }
    finally { setLoading(false); }
  }, [scope, org]);

  useEffect(() => { load(); }, [load]);

  const buildPayload = (): api.CloudAccountPayload => {
    const { alias, cloud_type, fields } = form;
    return { alias, cloud_type, [cloud_type]: fields } as api.CloudAccountPayload;
  };

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true); setFormError(null);
    try {
      const payload = buildPayload();
      if (scope === 'org') await api.createOrgCloudAccount(org!.id, payload);
      else await api.createPersonalCloudAccount(payload);
      setShowAdd(false);
      setForm({ alias: '', cloud_type: 'aws', fields: {} });
      load();
    } catch (err) { setFormError(errMsg(err)); }
    finally { setSaving(false); }
  };

  const handleValidate = async (account: CloudAccount) => {
    setValidating(account.id);
    try {
      const updated = scope === 'org'
        ? await api.validateOrgCloudAccount(org!.id, account.id)
        : await api.validatePersonalCloudAccount(account.id);
      setAccounts(a => a.map(x => x.id === updated.id ? updated : x));
    } catch (err) { alert(errMsg(err)); }
    finally { setValidating(null); }
  };

  const handleDelete = async (account: CloudAccount) => {
    if (!window.confirm(`Disconnect "${account.alias}"?`)) return;
    try {
      if (scope === 'org') await api.deleteOrgCloudAccount(org!.id, account.id);
      else await api.deletePersonalCloudAccount(account.id);
      setAccounts(a => a.filter(x => x.id !== account.id));
    } catch (err) { alert(errMsg(err)); }
  };

  return (
    <div className="space-y-5 animate-fadeIn">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <ScopeToggle scope={scope} onChange={setScope} orgName={org?.name} />
        <button
          onClick={() => setShowAdd(true)}
          disabled={scope === 'org' && !org}
          className="button-primary flex items-center gap-2"
        >
          <Plus className="w-4 h-4" /> Connect account
        </button>
      </div>

      {scope === 'org' && !org ? <NoOrgNotice /> : (
        <>
          {loading && <p className="text-sm text-gray-400 py-4">Loading…</p>}

          {!loading && accounts.length === 0 && (
            <div className="text-center py-14">
              <Cloud className="w-10 h-10 text-gray-200 mx-auto mb-3" />
              <p className="text-sm text-gray-400">No cloud accounts connected yet.</p>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {accounts.map(acc => (
              <div key={acc.id} className="card-base flex flex-col gap-3">
                <div className="flex items-start justify-between">
                  <div>
                    <span className={`badge-base text-xs font-semibold ${CLOUD_COLORS[acc.cloud_type]}`}>
                      {CLOUD_LABELS[acc.cloud_type]}
                    </span>
                    <h4 className="font-semibold text-gray-900 mt-2">{acc.alias}</h4>
                    {acc.account_id && (
                      <p className="text-xs text-gray-400 font-mono mt-0.5">{acc.account_id}</p>
                    )}
                  </div>
                  <div className="flex items-center gap-1">
                    {STATUS_ICON[acc.status]}
                  </div>
                </div>

                {acc.error_message && (
                  <p className="text-xs text-danger-600 bg-danger-50 rounded px-2 py-1">
                    {acc.error_message}
                  </p>
                )}

                <div className="flex gap-2 mt-auto pt-2 border-t border-gray-100">
                  <button
                    onClick={() => handleValidate(acc)}
                    disabled={validating === acc.id}
                    className="button-secondary flex-1 flex items-center justify-center gap-1.5 text-sm py-1.5"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${validating === acc.id ? 'animate-spin' : ''}`} />
                    {validating === acc.id ? 'Checking…' : 'Validate'}
                  </button>
                  <button
                    onClick={() => handleDelete(acc)}
                    className="px-3 py-1.5 rounded-lg text-gray-400 hover:text-danger-500 hover:bg-danger-50 transition-colors"
                    title="Disconnect"
                  >
                    <Trash2 className="w-4 h-4" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      {/* Connect account modal */}
      {showAdd && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
          <div className="bg-white rounded-xl shadow-2xl w-full max-w-lg mx-4 animate-slideInUp max-h-[90vh] flex flex-col">
            <div className="px-6 py-4 border-b border-gray-100 flex items-center justify-between flex-shrink-0">
              <h3 className="font-semibold text-gray-900">Connect cloud account</h3>
              <button onClick={() => setShowAdd(false)} className="text-gray-400 hover:text-gray-600">✕</button>
            </div>
            <form onSubmit={handleAdd} className="px-6 py-4 space-y-4 overflow-y-auto">
              {formError && <p className="alert alert-error">{formError}</p>}

              <div className="form-group">
                <label className="form-label">Alias</label>
                <input
                  className="input-base w-full"
                  placeholder={`Production ${CLOUD_LABELS[form.cloud_type]}`}
                  value={form.alias}
                  onChange={e => setForm(f => ({ ...f, alias: e.target.value }))}
                  required
                />
              </div>

              <div className="form-group">
                <label className="form-label">Cloud provider</label>
                <div className="flex gap-2">
                  {(['aws', 'azure', 'gcp'] as CloudType[]).map(ct => (
                    <button
                      key={ct}
                      type="button"
                      onClick={() => setForm(f => {
                        // Auto-update alias only if it's empty or still matches the previous auto-suggestion
                        const prevSuggestion = `Production ${CLOUD_LABELS[f.cloud_type]}`;
                        const autoAlias = (!f.alias || f.alias === prevSuggestion)
                          ? `Production ${CLOUD_LABELS[ct]}`
                          : f.alias;
                        return { ...f, cloud_type: ct, alias: autoAlias, fields: {} };
                      })}
                      className={`flex-1 py-2 rounded-lg border text-sm font-semibold transition-all ${
                        form.cloud_type === ct
                          ? `${CLOUD_COLORS[ct]} border-current`
                          : 'border-gray-200 text-gray-500 hover:border-gray-300'
                      }`}
                    >
                      {CLOUD_LABELS[ct]}
                    </button>
                  ))}
                </div>
              </div>

              {CLOUD_FIELDS[form.cloud_type].map(f => (
                <div key={f.key} className="form-group">
                  <label className="form-label">{f.label}</label>
                  {f.multiline ? (
                    <textarea
                      className="form-textarea w-full h-28 font-mono text-xs"
                      placeholder='{ "type": "service_account", ... }'
                      value={form.fields[f.key] ?? ''}
                      onChange={e => setForm(prev => ({ ...prev, fields: { ...prev.fields, [f.key]: e.target.value } }))}
                      required
                    />
                  ) : (
                    <input
                      className="input-base w-full"
                      placeholder={f.placeholder}
                      value={form.fields[f.key] ?? ''}
                      onChange={e => setForm(prev => ({ ...prev, fields: { ...prev.fields, [f.key]: e.target.value } }))}
                      required
                    />
                  )}
                </div>
              ))}

              <div className="flex items-center gap-2 text-xs text-gray-400 bg-gray-50 rounded-lg px-3 py-2">
                <ShieldCheck className="w-3.5 h-3.5 flex-shrink-0" />
                Credentials are validated and then stored exclusively in Azure Key Vault. They never touch the database.
              </div>
            </form>
            <div className="px-6 py-4 border-t border-gray-100 flex justify-end gap-2 flex-shrink-0">
              <button type="button" onClick={() => setShowAdd(false)} className="button-secondary">Cancel</button>
              <button
                type="submit"
                form="cloud-account-form"
                disabled={saving}
                onClick={handleAdd}
                className="button-primary"
              >
                {saving ? 'Validating & connecting…' : 'Connect'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

// ── Main page ─────────────────────────────────────────────────────────────────

type Tab = 'org' | 'credentials' | 'cloud';

const TABS: { id: Tab; label: string; icon: React.ReactNode }[] = [
  { id: 'org',         label: 'Organization',  icon: <Building2 className="w-4 h-4" /> },
  { id: 'credentials', label: 'Credentials',   icon: <KeyRound  className="w-4 h-4" /> },
  { id: 'cloud',       label: 'Cloud Accounts',icon: <Cloud     className="w-4 h-4" /> },
];

const SettingsPage: React.FC = () => {
  const [tab, setTab]     = useState<Tab>('org');
  const [org, setOrg]     = useState<Organization | null>(null);

  return (
    <div className="space-y-6 animate-fadeIn">
      {/* Header */}
      <div>
        <h1 className="text-3xl font-bold text-gray-900">Settings</h1>
        <p className="text-sm text-gray-500 mt-1">
          Manage your organization, credentials, and connected cloud accounts.
        </p>
      </div>

      {/* Tabs */}
      <div className="border-b border-gray-200">
        <nav className="flex gap-0" aria-label="Settings tabs">
          {TABS.map(t => (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              className={`flex items-center gap-2 px-5 py-3 text-sm font-medium border-b-2 transition-colors ${
                tab === t.id
                  ? 'border-primary-600 text-primary-600'
                  : 'border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300'
              }`}
            >
              {t.icon}
              {t.label}
            </button>
          ))}
        </nav>
      </div>

      {/* Tab content */}
      <div className="max-w-4xl">
        {tab === 'org'         && <OrgTab         onOrgChange={setOrg} />}
        {tab === 'credentials' && <CredentialsTab org={org} />}
        {tab === 'cloud'       && <CloudAccountsTab org={org} />}
      </div>
    </div>
  );
};

export default SettingsPage;
