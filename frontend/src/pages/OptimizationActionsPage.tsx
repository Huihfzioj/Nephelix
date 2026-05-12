import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ListChecks, Check, X, BellOff, RefreshCw, TrendingDown, History } from 'lucide-react';
import { listPersonalCloudAccounts } from '../api/settingsApi';
import { CloudAccount } from '../types/settings';
import {
  listRecActions, updateRecAction,
  RecAction, RecActionStatus,
} from '../api/recommendationActionsApi';

const TYPE_LABELS: Record<string, string> = {
  rightsizing: 'Rightsizing',
  ri_sp:       'RI / Savings Plan',
  orphan:      'Orphaned resource',
  cost:        'Cost recommendation',
  k8s_rightsizing: 'K8s rightsizing',
};

const TYPE_COLORS: Record<string, string> = {
  rightsizing:     'bg-blue-50 text-blue-700',
  ri_sp:           'bg-purple-50 text-purple-700',
  orphan:          'bg-orange-50 text-orange-700',
  cost:            'bg-indigo-50 text-indigo-700',
  k8s_rightsizing: 'bg-cyan-50 text-cyan-700',
};

const STATUS_COLORS: Record<RecActionStatus, string> = {
  pending:   'bg-yellow-50 text-yellow-700',
  approved:  'bg-emerald-50 text-emerald-700',
  dismissed: 'bg-gray-100 text-gray-500',
  snoozed:   'bg-amber-50 text-amber-700',
};

function fmt(n: number | null) {
  if (n == null) return '—';
  return n.toLocaleString('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });
}

interface SnoozeModalProps {
  rec: RecAction;
  onClose: () => void;
  onSnooze: (until: string) => void;
}

function SnoozeModal({ rec, onClose, onSnooze }: SnoozeModalProps) {
  const [until, setUntil] = useState('');
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40">
      <div className="bg-white rounded-xl shadow-xl w-full max-w-sm p-6 space-y-4">
        <h3 className="font-semibold text-gray-900 text-sm">Snooze recommendation</h3>
        <p className="text-xs text-gray-500 line-clamp-2">{rec.title}</p>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Snooze until</label>
          <input type="datetime-local" value={until} onChange={e => setUntil(e.target.value)}
            className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        </div>
        <div className="flex gap-2 justify-end">
          <button onClick={onClose}
            className="px-4 py-2 text-sm rounded-lg border border-gray-200 hover:bg-gray-50">Cancel</button>
          <button disabled={!until} onClick={() => onSnooze(until)}
            className="px-4 py-2 text-sm rounded-lg bg-amber-500 text-white hover:bg-amber-600 disabled:opacity-40">
            Snooze
          </button>
        </div>
      </div>
    </div>
  );
}

interface RecCardProps {
  rec: RecAction;
  onUpdate: (id: string, status: RecActionStatus, snoozeUntil?: string) => Promise<void>;
}

function RecCard({ rec, onUpdate }: RecCardProps) {
  const [busy, setBusy]         = useState(false);
  const [snoozing, setSnoozing] = useState(false);

  const act = async (status: RecActionStatus, snoozeUntil?: string) => {
    setBusy(true);
    try { await onUpdate(rec.id, status, snoozeUntil); }
    finally { setBusy(false); }
  };

  const typeLabel = TYPE_LABELS[rec.recommendation_type] ?? rec.recommendation_type;
  const typeColor = TYPE_COLORS[rec.recommendation_type] ?? 'bg-gray-50 text-gray-600';

  return (
    <>
      {snoozing && (
        <SnoozeModal
          rec={rec}
          onClose={() => setSnoozing(false)}
          onSnooze={(until) => { setSnoozing(false); act('snoozed', until); }}
        />
      )}
      <div className="bg-white border border-gray-100 rounded-xl p-4 shadow-sm flex flex-col gap-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap mb-1">
              <span className={`text-xs font-medium px-2 py-0.5 rounded-full ${typeColor}`}>{typeLabel}</span>
              <span className={`text-xs font-medium px-2 py-0.5 rounded-full ${STATUS_COLORS[rec.status]}`}>
                {rec.status.charAt(0).toUpperCase() + rec.status.slice(1)}
              </span>
            </div>
            <p className="font-medium text-gray-900 text-sm leading-snug">{rec.title}</p>
            {rec.description && (
              <p className="text-xs text-gray-500 mt-0.5">{rec.description}</p>
            )}
            {rec.resource_id && (
              <p className="text-xs text-gray-400 font-mono mt-0.5 truncate">{rec.resource_id}</p>
            )}
          </div>
          {rec.potential_savings_usd != null && (
            <div className="text-right flex-shrink-0">
              <div className="flex items-center gap-1 text-emerald-600">
                <TrendingDown className="w-3.5 h-3.5" />
                <span className="text-sm font-semibold">{fmt(rec.potential_savings_usd)}</span>
              </div>
              <p className="text-xs text-gray-400">/ mo savings</p>
            </div>
          )}
        </div>

        {rec.status === 'pending' && (
          <div className="flex gap-2 flex-wrap">
            <button disabled={busy} onClick={() => act('approved')}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-emerald-300
                text-emerald-700 hover:bg-emerald-50 disabled:opacity-40">
              <Check className="w-3.5 h-3.5" /> Approve
            </button>
            <button disabled={busy} onClick={() => setSnoozing(true)}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-amber-300
                text-amber-700 hover:bg-amber-50 disabled:opacity-40">
              <BellOff className="w-3.5 h-3.5" /> Snooze
            </button>
            <button disabled={busy} onClick={() => act('dismissed')}
              className="flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-gray-200
                text-gray-500 hover:bg-gray-50 disabled:opacity-40">
              <X className="w-3.5 h-3.5" /> Dismiss
            </button>
          </div>
        )}

        {rec.status === 'approved' && rec.reviewed_at && (
          <p className="text-xs text-emerald-600">
            Approved {new Date(rec.reviewed_at).toLocaleDateString()} ·{' '}
            <button onClick={() => act('pending')} className="underline text-gray-400">reopen</button>
          </p>
        )}

        {rec.status === 'snoozed' && rec.snooze_until && (
          <p className="text-xs text-amber-600">
            Snoozed until {new Date(rec.snooze_until).toLocaleString()} ·{' '}
            <button onClick={() => act('pending')} className="underline text-gray-400">reopen</button>
          </p>
        )}

        {rec.status === 'dismissed' && (
          <button onClick={() => act('pending')}
            className="text-xs text-gray-400 underline self-start">Reopen</button>
        )}
      </div>
    </>
  );
}

export default function OptimizationActionsPage() {
  const navigate = useNavigate();
  const [accounts, setAccounts] = useState<CloudAccount[]>([]);
  const [selected, setSelected] = useState('');
  const [recs, setRecs]         = useState<RecAction[]>([]);
  const [filter, setFilter]     = useState<RecActionStatus | ''>('pending');
  const [loading, setLoading]   = useState(false);
  const [error, setError]       = useState('');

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
    setLoading(true);
    setError('');
    listRecActions({
      account_id: selected || undefined,
      status: filter as RecActionStatus || undefined,
    })
      .then(setRecs)
      .catch(() => setError('Failed to load recommendations'))
      .finally(() => setLoading(false));
  };

  useEffect(() => { load(); }, [selected, filter]);

  const handleUpdate = async (id: string, status: RecActionStatus, snoozeUntil?: string) => {
    await updateRecAction(id, { status, snooze_until: snoozeUntil });
    load();
  };

  const totalSavings = recs
    .filter(r => r.status === 'pending')
    .reduce((s, r) => s + (r.potential_savings_usd ?? 0), 0);

  return (
    <div className="p-6 space-y-6 max-w-3xl mx-auto">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <ListChecks className="w-6 h-6 text-indigo-500" />
          <div>
            <h1 className="text-xl font-bold text-gray-900">Optimization Queue</h1>
            <p className="text-sm text-gray-500">Approve, snooze, or dismiss cost recommendations</p>
          </div>
        </div>
        <div className="flex gap-2">
          <button onClick={() => navigate('/activity')}
            className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
              text-gray-600 hover:bg-gray-50">
            <History className="w-4 h-4" /> Activity log
          </button>
          <button onClick={load} disabled={loading}
            className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
              text-gray-600 hover:bg-gray-50 disabled:opacity-40">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </button>
        </div>
      </div>

      <div className="flex gap-3 flex-wrap">
        <select value={selected} onChange={e => setSelected(e.target.value)}
          className="border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400">
          <option value="">All accounts</option>
          {accounts.map(a => (
            <option key={a.id} value={a.id}>{a.alias} ({a.cloud_type.toUpperCase()})</option>
          ))}
        </select>

        <select value={filter} onChange={e => setFilter(e.target.value as RecActionStatus | '')}
          className="border border-gray-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400">
          <option value="">All statuses</option>
          <option value="pending">Pending</option>
          <option value="approved">Approved</option>
          <option value="snoozed">Snoozed</option>
          <option value="dismissed">Dismissed</option>
        </select>
      </div>

      {recs.length > 0 && filter === 'pending' && totalSavings > 0 && (
        <div className="bg-emerald-50 border border-emerald-200 rounded-xl px-4 py-3 flex items-center gap-3">
          <TrendingDown className="w-5 h-5 text-emerald-600 flex-shrink-0" />
          <p className="text-sm text-emerald-800">
            <span className="font-semibold">
              {totalSavings.toLocaleString('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 })}
            </span>{' '}
            estimated monthly savings pending review across {recs.filter(r => r.status === 'pending').length} recommendations
          </p>
        </div>
      )}

      {error && <p className="text-red-500 text-sm">{error}</p>}

      {!loading && recs.length === 0 && (
        <div className="text-center py-16 text-gray-400 text-sm">
          No recommendations found. Run a cost report to populate the queue.
        </div>
      )}

      <div className="space-y-3">
        {recs.map(r => (
          <RecCard key={r.id} rec={r} onUpdate={handleUpdate} />
        ))}
      </div>
    </div>
  );
}
