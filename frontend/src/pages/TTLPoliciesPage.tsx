import { useState, useEffect, useCallback } from 'react';
import { Clock, Plus, Trash2, Zap, AlertTriangle, Shield } from 'lucide-react';
import * as ttlApi from '../api/ttlApi';
import * as settingsApi from '../api/settingsApi';
import { getTTLViolations, type TTLViolation } from '../api/finopsApi';
import type { CloudAccount } from '../types/settings';

// ── helpers ──────────────────────────────────────────────────────────────────

const RESOURCE_TYPES = [
  { value: 'ec2_instance', label: 'EC2 Instance' },
  { value: 'rds_instance', label: 'RDS Instance' },
  { value: 'volume',       label: 'EBS Volume (unattached)' },
  { value: 'snapshot',     label: 'EBS Snapshot' },
];

const ACTIONS = [
  { value: 'notify',    label: 'Notify only' },
  { value: 'stop',      label: 'Stop resource' },
  { value: 'terminate', label: 'Terminate resource' },
];

const ACTION_BADGE: Record<string, string> = {
  notify:    'bg-blue-100 text-blue-800',
  stop:      'bg-yellow-100 text-yellow-800',
  terminate: 'bg-red-100 text-red-800',
};

function fmtAge(h: number) {
  if (h < 48) return `${h}h`;
  if (h < 24 * 30) return `${Math.round(h / 24)}d`;
  return `${Math.round(h / 24 / 30)}mo`;
}

// ── PolicyForm ────────────────────────────────────────────────────────────────

interface PolicyFormProps {
  initial?: ttlApi.TTLPolicy | null;
  onSave: (body: ttlApi.TTLPolicyCreate) => void;
  onCancel: () => void;
}

function PolicyForm({ initial, onSave, onCancel }: PolicyFormProps) {
  const [name,    setName]    = useState(initial?.name              ?? '');
  const [resType, setResType] = useState(initial?.resource_type     ?? 'ec2_instance');
  const [maxAge,  setMaxAge]  = useState(initial?.max_age_hours     ?? 168);
  const [action,  setAction]  = useState(initial?.action            ?? 'notify');
  const [tagKey,  setTagKey]  = useState(initial?.tag_filter_key    ?? '');
  const [tagVal,  setTagVal]  = useState(initial?.tag_filter_val    ?? '');
  const [enabled, setEnabled] = useState(initial?.enabled           ?? true);

  function submit(e: React.FormEvent) {
    e.preventDefault();
    onSave({
      name, resource_type: resType, max_age_hours: maxAge, action, enabled,
      tag_filter_key: tagKey || null,
      tag_filter_val: tagVal || null,
    });
  }

  return (
    <form onSubmit={submit} className="space-y-4">
      <div>
        <label className="block text-sm font-medium text-gray-700 mb-1">Policy name</label>
        <input
          value={name} onChange={e => setName(e.target.value)} required
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
          placeholder="e.g. Dev instances 7-day TTL"
        />
      </div>

      <div className="grid grid-cols-2 gap-4">
        <div>
          <label className="block text-sm font-medium text-gray-700 mb-1">Resource type</label>
          <select value={resType} onChange={e => setResType(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none">
            {RESOURCE_TYPES.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
          </select>
        </div>
        <div>
          <label className="block text-sm font-medium text-gray-700 mb-1">Max age (hours)</label>
          <input
            type="number" min={1} value={maxAge} onChange={e => setMaxAge(+e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
          />
          <p className="text-xs text-gray-400 mt-1">{fmtAge(maxAge)}</p>
        </div>
      </div>

      <div>
        <label className="block text-sm font-medium text-gray-700 mb-1">Action when violated</label>
        <select value={action} onChange={e => setAction(e.target.value)}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none">
          {ACTIONS.map(a => <option key={a.value} value={a.value}>{a.label}</option>)}
        </select>
        {action !== 'notify' && (
          <p className="text-xs text-yellow-600 mt-1 flex items-center gap-1">
            <AlertTriangle size={12} /> Violations endpoint returns these items — actual enforcement requires a scheduled job.
          </p>
        )}
      </div>

      <div className="grid grid-cols-2 gap-4">
        <div>
          <label className="block text-sm font-medium text-gray-700 mb-1">Tag filter key (optional)</label>
          <input
            value={tagKey} onChange={e => setTagKey(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
            placeholder="e.g. Environment"
          />
        </div>
        <div>
          <label className="block text-sm font-medium text-gray-700 mb-1">Tag filter value</label>
          <input
            value={tagVal} onChange={e => setTagVal(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
            placeholder="e.g. dev"
          />
        </div>
      </div>

      <label className="flex items-center gap-2 cursor-pointer">
        <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)}
          className="rounded border-gray-300 text-indigo-600" />
        <span className="text-sm text-gray-700">Policy enabled</span>
      </label>

      <div className="flex justify-end gap-3 pt-2">
        <button type="button" onClick={onCancel}
          className="px-4 py-2 text-sm border border-gray-300 rounded-lg text-gray-700 hover:bg-gray-50">
          Cancel
        </button>
        <button type="submit"
          className="px-4 py-2 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700">
          Save policy
        </button>
      </div>
    </form>
  );
}

// ── ViolationsPanel ───────────────────────────────────────────────────────────

function ViolationsPanel({ violations }: { violations: TTLViolation[] }) {
  if (violations.length === 0) return (
    <div className="text-center py-8 text-gray-500">
      <Shield size={32} className="mx-auto mb-2 text-green-400" />
      <p>No TTL violations found.</p>
    </div>
  );

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-gray-500 border-b">
            <th className="pb-2 pr-4">Resource</th>
            <th className="pb-2 pr-4">Type</th>
            <th className="pb-2 pr-4">Region</th>
            <th className="pb-2 pr-4">Age</th>
            <th className="pb-2 pr-4">Policy</th>
            <th className="pb-2 pr-4">Action</th>
            <th className="pb-2">Est. cost/mo</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {violations.map((v, i) => (
            <tr key={i}>
              <td className="py-2 pr-4 font-mono text-xs max-w-[200px] truncate">{v.name}</td>
              <td className="py-2 pr-4 text-gray-600">{v.resource_type}</td>
              <td className="py-2 pr-4 text-gray-600">{v.region}</td>
              <td className="py-2 pr-4 font-medium text-orange-600">{fmtAge(v.age_hours)}</td>
              <td className="py-2 pr-4 text-gray-600">{v.policy_name}</td>
              <td className="py-2 pr-4">
                <span className={`px-2 py-0.5 rounded text-xs font-medium ${ACTION_BADGE[v.action] ?? 'bg-gray-100 text-gray-600'}`}>
                  {v.action}
                </span>
              </td>
              <td className="py-2 text-gray-700">${v.estimated_monthly_cost_usd.toFixed(2)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function TTLPoliciesPage() {
  const [awsAccounts,  setAwsAccounts]  = useState<CloudAccount[]>([]);
  const [selected,     setSelected]     = useState<CloudAccount | null>(null);
  const [policies,     setPolicies]     = useState<ttlApi.TTLPolicy[]>([]);
  const [violations,   setViolations]   = useState<TTLViolation[]>([]);
  const [showForm,     setShowForm]     = useState(false);
  const [editing,      setEditing]      = useState<ttlApi.TTLPolicy | null>(null);
  const [scanLoading,  setScanLoading]  = useState(false);
  const [tab,          setTab]          = useState<'policies' | 'violations'>('policies');
  const [error,        setError]        = useState('');
  const [loadingAccts, setLoadingAccts] = useState(true);

  // Load connected AWS accounts on mount
  useEffect(() => {
    setLoadingAccts(true);
    settingsApi.listPersonalCloudAccounts()
      .then(all => {
        const aws = all.filter(a => a.cloud_type === 'aws' && a.status === 'active');
        setAwsAccounts(aws);
        if (aws.length === 1) setSelected(aws[0]);
      })
      .catch(() => {})
      .finally(() => setLoadingAccts(false));
  }, []);

  const accountId = selected?.id ?? '';

  const load = useCallback(async () => {
    if (!accountId) return;
    try {
      setPolicies(await ttlApi.listPolicies(accountId));
    } catch { /* ignore */ }
  }, [accountId]);

  useEffect(() => { load(); }, [load]);

  async function handleSave(body: ttlApi.TTLPolicyCreate) {
    try {
      if (editing) {
        await ttlApi.updatePolicy(accountId, editing.id, body);
      } else {
        await ttlApi.createPolicy(accountId, body);
      }
      setShowForm(false);
      setEditing(null);
      load();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to save policy');
    }
  }

  async function handleDelete(id: string) {
    if (!confirm('Delete this TTL policy?')) return;
    await ttlApi.deletePolicy(accountId, id);
    load();
  }

  async function runScan() {
    if (!accountId) return;
    setScanLoading(true);
    try {
      const v = await getTTLViolations(accountId);
      setViolations(v);
      setTab('violations');
    } catch { /* ignore */ } finally {
      setScanLoading(false);
    }
  }

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div className="flex items-center gap-3">
        <Clock size={24} className="text-indigo-600" />
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Resource TTL Policies</h1>
          <p className="text-sm text-gray-500">
            Auto-detect AWS resources that have exceeded their allowed lifetime
          </p>
        </div>
        <span className="ml-2 px-2 py-0.5 text-xs font-medium bg-yellow-100 text-yellow-800 rounded-full border border-yellow-200">
          AWS only
        </span>
      </div>

      {/* Account selector */}
      <div className="bg-white rounded-xl border border-gray-200 p-4 flex items-end gap-4">
        <div className="flex-1">
          <label className="block text-sm font-medium text-gray-700 mb-1">AWS account</label>
          {loadingAccts ? (
            <div className="h-9 bg-gray-100 rounded-lg animate-pulse" />
          ) : awsAccounts.length === 0 ? (
            <p className="text-sm text-gray-500 py-1">
              No active AWS accounts connected.{' '}
              <a href="/settings" className="text-indigo-600 hover:underline">Add one in Settings.</a>
            </p>
          ) : (
            <select
              value={selected?.id ?? ''}
              onChange={e => {
                const acct = awsAccounts.find(a => a.id === e.target.value) ?? null;
                setSelected(acct);
                setPolicies([]);
                setViolations([]);
              }}
              className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
            >
              <option value="">— select account —</option>
              {awsAccounts.map(a => (
                <option key={a.id} value={a.id}>
                  {a.alias} {a.account_id ? `(${a.account_id})` : ''}
                </option>
              ))}
            </select>
          )}
        </div>
        <button
          onClick={runScan} disabled={!accountId || scanLoading}
          className="flex items-center gap-2 px-4 py-2 text-sm bg-orange-600 text-white rounded-lg hover:bg-orange-700 disabled:opacity-50">
          <Zap size={14} />
          {scanLoading ? 'Scanning…' : 'Scan violations'}
        </button>
      </div>

      {error && (
        <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg p-3 text-sm">{error}</div>
      )}

      {selected && (
        <>
          {/* Tabs */}
          <div className="border-b border-gray-200 flex gap-4">
            {(['policies', 'violations'] as const).map(t => (
              <button key={t} onClick={() => setTab(t)}
                className={`pb-2 text-sm font-medium border-b-2 transition-colors ${
                  tab === t ? 'border-indigo-600 text-indigo-600' : 'border-transparent text-gray-500 hover:text-gray-700'
                }`}>
                {t === 'policies' ? `Policies (${policies.length})` : `Violations (${violations.length})`}
              </button>
            ))}
          </div>

          {/* Policies tab */}
          {tab === 'policies' && (
            <div className="bg-white rounded-xl border border-gray-200 p-6 space-y-4">
              <div className="flex items-center justify-between">
                <h2 className="font-semibold text-gray-800">TTL Policies</h2>
                {!showForm && (
                  <button
                    onClick={() => { setEditing(null); setShowForm(true); }}
                    className="flex items-center gap-2 px-3 py-1.5 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700">
                    <Plus size={14} /> Add policy
                  </button>
                )}
              </div>

              {showForm && (
                <div className="border border-gray-200 rounded-lg p-4 bg-gray-50">
                  <PolicyForm
                    initial={editing}
                    onSave={handleSave}
                    onCancel={() => { setShowForm(false); setEditing(null); }}
                  />
                </div>
              )}

              {policies.length === 0 && !showForm ? (
                <p className="text-sm text-gray-500 py-4 text-center">No policies defined yet.</p>
              ) : (
                <div className="space-y-3">
                  {policies.map(p => (
                    <div key={p.id} className="flex items-center justify-between p-3 border border-gray-100 rounded-lg">
                      <div>
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-sm text-gray-800">{p.name}</span>
                          {!p.enabled && (
                            <span className="px-2 py-0.5 text-xs bg-gray-100 text-gray-500 rounded">disabled</span>
                          )}
                        </div>
                        <p className="text-xs text-gray-500 mt-0.5">
                          {RESOURCE_TYPES.find(r => r.value === p.resource_type)?.label ?? p.resource_type}
                          {' · '}max {fmtAge(p.max_age_hours)}
                          {p.tag_filter_key ? ` · tag: ${p.tag_filter_key}=${p.tag_filter_val}` : ''}
                        </p>
                      </div>
                      <div className="flex items-center gap-3">
                        <span className={`px-2 py-0.5 rounded text-xs font-medium ${ACTION_BADGE[p.action] ?? 'bg-gray-100'}`}>
                          {p.action}
                        </span>
                        <button
                          onClick={() => { setEditing(p); setShowForm(true); }}
                          className="text-xs text-indigo-600 hover:underline">
                          Edit
                        </button>
                        <button onClick={() => handleDelete(p.id)}
                          className="text-gray-400 hover:text-red-500">
                          <Trash2 size={14} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Violations tab */}
          {tab === 'violations' && (
            <div className="bg-white rounded-xl border border-gray-200 p-6">
              <h2 className="font-semibold text-gray-800 mb-4">Policy Violations</h2>
              <ViolationsPanel violations={violations} />
            </div>
          )}
        </>
      )}
    </div>
  );
}
