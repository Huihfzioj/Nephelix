import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Activity, BellOff, CheckCircle, XCircle, RefreshCw, History } from 'lucide-react';
import { listPersonalCloudAccounts } from '../api/settingsApi';
import { CloudAccount } from '../types/settings';
import {
  listAnomalies, updateAnomalyStatus,
  Anomaly, AnomalyStatus,
} from '../api/anomaliesApi';

const STATUS_LABELS: Record<AnomalyStatus, string> = {
  active:        'Active',
  snoozed:       'Snoozed',
  false_positive:'False positive',
  resolved:      'Resolved',
};

const STATUS_COLORS: Record<AnomalyStatus, string> = {
  active:        'bg-red-100 text-red-700',
  snoozed:       'bg-amber-100 text-amber-700',
  false_positive:'bg-gray-100 text-gray-500',
  resolved:      'bg-emerald-100 text-emerald-700',
};

function fmt(n: number) {
  return n.toLocaleString('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
}

interface SnoozeModalProps {
  anomaly: Anomaly;
  onClose: () => void;
  onSnooze: (until: string, notes: string) => void;
}

function SnoozeModal({ anomaly, onClose, onSnooze }: SnoozeModalProps) {
  const [until, setUntil] = useState('');
  const [notes, setNotes] = useState('');
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40">
      <div className="bg-white rounded-xl shadow-xl w-full max-w-sm p-6 space-y-4">
        <h3 className="font-semibold text-gray-900">Snooze anomaly — {anomaly.detected_date}</h3>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Snooze until</label>
          <input type="datetime-local" value={until} onChange={e => setUntil(e.target.value)}
            className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Notes (optional)</label>
          <textarea value={notes} onChange={e => setNotes(e.target.value)} rows={2}
            className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm resize-none focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        </div>
        <div className="flex gap-2 justify-end">
          <button onClick={onClose}
            className="px-4 py-2 text-sm rounded-lg border border-gray-200 hover:bg-gray-50">Cancel</button>
          <button disabled={!until} onClick={() => onSnooze(until, notes)}
            className="px-4 py-2 text-sm rounded-lg bg-amber-500 text-white hover:bg-amber-600 disabled:opacity-40">
            Snooze
          </button>
        </div>
      </div>
    </div>
  );
}

interface AnomalyCardProps {
  anomaly: Anomaly;
  onUpdate: (id: string, next: AnomalyStatus, snoozeUntil?: string, notes?: string) => Promise<void>;
}

function AnomalyCard({ anomaly, onUpdate }: AnomalyCardProps) {
  const [busy, setBusy] = useState(false);
  const [snoozing, setSnoozing] = useState(false);

  const act = async (status: AnomalyStatus, snoozeUntil?: string, notes?: string) => {
    setBusy(true);
    try { await onUpdate(anomaly.id, status, snoozeUntil, notes); }
    finally { setBusy(false); }
  };

  return (
    <>
      {snoozing && (
        <SnoozeModal
          anomaly={anomaly}
          onClose={() => setSnoozing(false)}
          onSnooze={(until, notes) => { setSnoozing(false); act('snoozed', until, notes); }}
        />
      )}
      <div className="bg-white border border-gray-100 rounded-xl p-4 shadow-sm flex flex-col gap-3">
        <div className="flex items-start justify-between gap-2">
          <div>
            <p className="font-semibold text-gray-900 text-sm">{anomaly.detected_date}</p>
            <p className="text-xs text-gray-500 mt-0.5">
              {fmt(anomaly.actual_cost_usd)} actual · {fmt(anomaly.expected_cost_usd)} expected ·{' '}
              <span className="text-red-600 font-medium">+{anomaly.deviation_pct.toFixed(0)}% spike</span>
            </p>
            {anomaly.notes && (
              <p className="text-xs text-gray-400 italic mt-1">{anomaly.notes}</p>
            )}
          </div>
          <span className={`text-xs font-medium px-2 py-0.5 rounded-full flex-shrink-0 ${STATUS_COLORS[anomaly.status]}`}>
            {STATUS_LABELS[anomaly.status]}
          </span>
        </div>

        {anomaly.status === 'active' && (
          <div className="flex gap-2 flex-wrap">
            <button disabled={busy} onClick={() => setSnoozing(true)}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-amber-300
                text-amber-700 hover:bg-amber-50 disabled:opacity-40">
              <BellOff className="w-3.5 h-3.5" /> Snooze
            </button>
            <button disabled={busy} onClick={() => act('false_positive')}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-gray-300
                text-gray-600 hover:bg-gray-50 disabled:opacity-40">
              <XCircle className="w-3.5 h-3.5" /> False positive
            </button>
            <button disabled={busy} onClick={() => act('resolved')}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-emerald-300
                text-emerald-700 hover:bg-emerald-50 disabled:opacity-40">
              <CheckCircle className="w-3.5 h-3.5" /> Resolve
            </button>
          </div>
        )}

        {anomaly.status === 'snoozed' && anomaly.snooze_until && (
          <p className="text-xs text-amber-600">
            Snoozed until {new Date(anomaly.snooze_until).toLocaleString()}
            {' · '}
            <button onClick={() => act('active')} className="underline">reopen</button>
          </p>
        )}

        {(anomaly.status === 'false_positive' || anomaly.status === 'resolved') && (
          <button onClick={() => act('active')}
            className="text-xs text-gray-400 underline self-start">Reopen</button>
        )}
      </div>
    </>
  );
}

export default function AnomalyFeedPage() {
  const navigate = useNavigate();
  const [accounts, setAccounts]   = useState<CloudAccount[]>([]);
  const [selected, setSelected]   = useState('');
  const [anomalies, setAnomalies] = useState<Anomaly[]>([]);
  const [filter, setFilter]       = useState<AnomalyStatus | ''>('');
  const [loading, setLoading]     = useState(false);
  const [error, setError]         = useState('');

  useEffect(() => {
    listPersonalCloudAccounts()
      .then(accts => {
        const active = accts.filter(a => a.status === 'active');
        setAccounts(active);
        if (active.length === 1) setSelected(active[0].id);
      })
      .catch(() => {});
  }, []);

  const load = () => {
    if (!selected) return;
    setLoading(true);
    setError('');
    listAnomalies(selected, filter as AnomalyStatus || undefined)
      .then(setAnomalies)
      .catch(() => setError('Failed to load anomalies'))
      .finally(() => setLoading(false));
  };

  useEffect(() => { load(); }, [selected, filter]);

  const handleUpdate = async (id: string, status: AnomalyStatus, snoozeUntil?: string, notes?: string) => {
    await updateAnomalyStatus(id, { status, snooze_until: snoozeUntil, notes });
    load();
  };

  const activeCount = anomalies.filter(a => a.status === 'active').length;

  return (
    <div className="p-6 space-y-6 max-w-3xl mx-auto">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Activity className="w-6 h-6 text-indigo-500" />
          <div>
            <h1 className="text-xl font-bold text-gray-900">Anomaly Feed</h1>
            <p className="text-sm text-gray-500">Snooze, mark false-positive, or resolve cost spikes</p>
          </div>
        </div>
        <div className="flex gap-2">
          <button onClick={() => navigate('/activity')}
            className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
              text-gray-600 hover:bg-gray-50">
            <History className="w-4 h-4" /> Activity log
          </button>
          <button onClick={load} disabled={loading || !selected}
            className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
              text-gray-600 hover:bg-gray-50 disabled:opacity-40">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </button>
        </div>
      </div>

      {/* Controls */}
      <div className="flex gap-3 flex-wrap">
        <select value={selected} onChange={e => setSelected(e.target.value)}
          className="border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400">
          <option value="">— select account —</option>
          {accounts.map(a => (
            <option key={a.id} value={a.id}>{a.alias} ({a.cloud_type.toUpperCase()})</option>
          ))}
        </select>

        <select value={filter} onChange={e => setFilter(e.target.value as AnomalyStatus | '')}
          className="border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400">
          <option value="">All statuses</option>
          <option value="active">Active</option>
          <option value="snoozed">Snoozed</option>
          <option value="false_positive">False positive</option>
          <option value="resolved">Resolved</option>
        </select>
      </div>

      {/* Summary bar */}
      {anomalies.length > 0 && (
        <div className="flex gap-4 text-sm">
          <span className="text-red-600 font-medium">{activeCount} active</span>
          <span className="text-gray-400">{anomalies.length} total shown</span>
        </div>
      )}

      {error && <p className="text-red-500 text-sm">{error}</p>}

      {!selected && (
        <div className="text-center py-16 text-gray-400 text-sm">
          Select a cloud account to view its anomaly feed.
        </div>
      )}

      {selected && !loading && anomalies.length === 0 && (
        <div className="text-center py-16 text-gray-400 text-sm">
          No anomalies found. Run a cost report to populate this feed.
        </div>
      )}

      <div className="space-y-3">
        {anomalies.map(a => (
          <AnomalyCard key={a.id} anomaly={a} onUpdate={handleUpdate} />
        ))}
      </div>
    </div>
  );
}
