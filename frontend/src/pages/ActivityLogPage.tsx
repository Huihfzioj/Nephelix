import React, { useEffect, useState } from 'react';
import { History, RefreshCw } from 'lucide-react';
import { listAuditLog, AuditLogEntry } from '../api/auditLogApi';

const ACTION_LABELS: Record<string, string> = {
  anomaly_snoozed:              'Snoozed anomaly',
  anomaly_false_positive:       'Marked false positive',
  anomaly_resolved:             'Resolved anomaly',
  anomaly_active:               'Reopened anomaly',
  recommendation_approved:      'Approved recommendation',
  recommendation_dismissed:     'Dismissed recommendation',
  recommendation_snoozed:       'Snoozed recommendation',
  recommendation_pending:       'Reopened recommendation',
};

const ACTION_COLORS: Record<string, string> = {
  anomaly_snoozed:          'bg-amber-100 text-amber-700',
  anomaly_false_positive:   'bg-gray-100 text-gray-500',
  anomaly_resolved:         'bg-emerald-100 text-emerald-700',
  anomaly_active:           'bg-red-100 text-red-600',
  recommendation_approved:  'bg-emerald-100 text-emerald-700',
  recommendation_dismissed: 'bg-gray-100 text-gray-500',
  recommendation_snoozed:   'bg-amber-100 text-amber-700',
  recommendation_pending:   'bg-blue-100 text-blue-700',
};

const ENTITY_FILTERS = [
  { value: '', label: 'All types' },
  { value: 'cost_anomaly', label: 'Anomalies' },
  { value: 'recommendation_action', label: 'Recommendations' },
];

function timeAgo(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime();
  const s = Math.floor(diff / 1000);
  if (s < 60)  return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60)  return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24)  return `${h}h ago`;
  return `${Math.floor(h / 24)}d ago`;
}

function LogRow({ entry }: { entry: AuditLogEntry }) {
  const label = ACTION_LABELS[entry.action_type] ?? entry.action_type.replace(/_/g, ' ');
  const color = ACTION_COLORS[entry.action_type] ?? 'bg-indigo-50 text-indigo-700';

  return (
    <div className="flex items-start gap-3 py-3 border-b border-gray-50 last:border-0">
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 flex-wrap">
          <span className={`text-xs font-medium px-2 py-0.5 rounded-full ${color}`}>{label}</span>
          <span className="text-xs text-gray-400">{entry.entity_type.replace(/_/g, ' ')}</span>
          {entry.entity_id && (
            <span className="text-xs text-gray-300 font-mono truncate max-w-[120px]">{entry.entity_id}</span>
          )}
        </div>
        {entry.details && Object.keys(entry.details).length > 0 && (
          <p className="text-xs text-gray-500 mt-1 line-clamp-1">
            {Object.entries(entry.details)
              .filter(([, v]) => v != null && v !== '')
              .map(([k, v]) => `${k}: ${v}`)
              .join(' · ')}
          </p>
        )}
      </div>
      <span className="text-xs text-gray-400 flex-shrink-0 mt-0.5" title={entry.created_at}>
        {timeAgo(entry.created_at)}
      </span>
    </div>
  );
}

export default function ActivityLogPage() {
  const [entries, setEntries]     = useState<AuditLogEntry[]>([]);
  const [entityFilter, setEntity] = useState('');
  const [loading, setLoading]     = useState(false);
  const [error, setError]         = useState('');

  const load = () => {
    setLoading(true);
    setError('');
    listAuditLog({ entity_type: entityFilter || undefined, limit: 200 })
      .then(setEntries)
      .catch(() => setError('Failed to load activity log'))
      .finally(() => setLoading(false));
  };

  useEffect(() => { load(); }, [entityFilter]);

  return (
    <div className="p-6 space-y-6 max-w-3xl mx-auto">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <History className="w-6 h-6 text-indigo-500" />
          <div>
            <h1 className="text-xl font-bold text-gray-900">Activity Log</h1>
            <p className="text-sm text-gray-500">Audit trail of all FinOps actions</p>
          </div>
        </div>
        <button onClick={load} disabled={loading}
          className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
            text-gray-600 hover:bg-gray-50 disabled:opacity-40">
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
        </button>
      </div>

      <div className="flex gap-3">
        <select value={entityFilter} onChange={e => setEntity(e.target.value)}
          className="border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400">
          {ENTITY_FILTERS.map(f => (
            <option key={f.value} value={f.value}>{f.label}</option>
          ))}
        </select>
        {entries.length > 0 && (
          <span className="self-center text-sm text-gray-400">{entries.length} entries</span>
        )}
      </div>

      {error && <p className="text-red-500 text-sm">{error}</p>}

      <div className="bg-white border border-gray-100 rounded-xl shadow-sm px-4">
        {!loading && entries.length === 0 && (
          <p className="text-center py-12 text-gray-400 text-sm">
            No activity yet. Approve or snooze a recommendation to see it here.
          </p>
        )}
        {entries.map(e => <LogRow key={e.id} entry={e} />)}
      </div>
    </div>
  );
}
