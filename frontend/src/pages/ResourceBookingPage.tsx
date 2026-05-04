import { useState, useEffect, useCallback } from 'react';
import { CalendarDays, Plus, Trash2, X, Clock, User } from 'lucide-react';
import * as bookingApi from '../api/bookingApi';
import * as settingsApi from '../api/settingsApi';
import type { CloudAccount } from '../types/settings';

// ── helpers ───────────────────────────────────────────────────────────────────

function fmtDt(iso: string) {
  const d = new Date(iso);
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function localIso(dt: Date) {
  // Returns "YYYY-MM-DDTHH:MM" suitable for datetime-local input
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

// ── BookingForm ───────────────────────────────────────────────────────────────

interface BookingFormProps {
  onSave: (body: bookingApi.BookingCreate) => Promise<void>;
  onCancel: () => void;
}

function BookingForm({ onSave, onCancel }: BookingFormProps) {
  const now   = new Date();
  const later = new Date(now.getTime() + 2 * 60 * 60 * 1000);

  const [title,  setTitle]  = useState('');
  const [notes,  setNotes]  = useState('');
  const [start,  setStart]  = useState(localIso(now));
  const [end,    setEnd]    = useState(localIso(later));
  const [saving, setSaving] = useState(false);
  const [err,    setErr]    = useState('');

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim()) return;
    setSaving(true);
    setErr('');
    try {
      await onSave({
        title: title.trim(),
        notes: notes.trim() || undefined,
        start_time: new Date(start).toISOString(),
        end_time:   new Date(end).toISOString(),
      });
    } catch (ex: unknown) {
      const msg = ex instanceof Error ? ex.message : 'Failed to create booking';
      // Extract API detail if available
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      setErr((ex as any)?.response?.data?.detail ?? msg);
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3 border border-gray-200 rounded-lg p-4 bg-gray-50">
      <div>
        <label className="block text-xs font-medium text-gray-700 mb-1">Title *</label>
        <input value={title} onChange={e => setTitle(e.target.value)} required
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none"
          placeholder="e.g. Load test — 2h window" />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">Start</label>
          <input type="datetime-local" value={start} onChange={e => setStart(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none" />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">End</label>
          <input type="datetime-local" value={end} onChange={e => setEnd(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none" />
        </div>
      </div>
      <div>
        <label className="block text-xs font-medium text-gray-700 mb-1">Notes</label>
        <textarea value={notes} onChange={e => setNotes(e.target.value)} rows={2}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none resize-none"
          placeholder="Optional — describe your usage" />
      </div>
      {err && <p className="text-xs text-red-600">{err}</p>}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onCancel}
          className="px-3 py-1.5 text-sm border border-gray-300 rounded-lg text-gray-700 hover:bg-gray-50">
          Cancel
        </button>
        <button type="submit" disabled={saving || !title.trim()}
          className="px-3 py-1.5 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700 disabled:opacity-50">
          {saving ? 'Booking…' : 'Book'}
        </button>
      </div>
    </form>
  );
}

// ── ResourcePanel ─────────────────────────────────────────────────────────────

interface ResourcePanelProps {
  resource: bookingApi.ShareableResource;
  onUnshare: () => void;
}

function ResourcePanel({ resource, onUnshare }: ResourcePanelProps) {
  const [bookings,    setBookings]    = useState<bookingApi.Booking[]>([]);
  const [showForm,    setShowForm]    = useState(false);
  const [expanded,    setExpanded]    = useState(false);

  const load = useCallback(() => {
    bookingApi.listBookings(resource.id).then(setBookings).catch(() => setBookings([]));
  }, [resource.id]);

  useEffect(() => { if (expanded) load(); }, [expanded, load]);

  async function handleBook(body: bookingApi.BookingCreate) {
    await bookingApi.createBooking(resource.id, body);
    setShowForm(false);
    load();
  }

  async function handleCancel(bookingId: string) {
    if (!confirm('Cancel this booking?')) return;
    await bookingApi.cancelBooking(bookingId);
    load();
  }

  const active = bookings.filter(b => b.status === 'active');
  const now    = new Date();
  const inUse  = active.some(b => new Date(b.start_time) <= now && new Date(b.end_time) >= now);

  return (
    <div className="border border-gray-200 rounded-xl overflow-hidden">
      {/* Header row */}
      <div
        className="flex items-center gap-3 px-4 py-3 bg-white cursor-pointer hover:bg-gray-50 select-none"
        onClick={() => setExpanded(e => !e)}
      >
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2">
            <span className="font-medium text-gray-800 text-sm">{resource.name}</span>
            {inUse && (
              <span className="px-1.5 py-0.5 text-xs bg-green-100 text-green-700 rounded-full font-medium">In use</span>
            )}
            {active.length > 0 && !inUse && (
              <span className="px-1.5 py-0.5 text-xs bg-blue-100 text-blue-700 rounded-full font-medium">
                {active.length} booking{active.length !== 1 ? 's' : ''}
              </span>
            )}
          </div>
          <p className="text-xs text-gray-400 mt-0.5 truncate">{resource.resource_type} · {resource.resource_id}</p>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          <button
            onClick={e => { e.stopPropagation(); setShowForm(f => !f); setExpanded(true); }}
            className="flex items-center gap-1 px-2 py-1 text-xs bg-indigo-600 text-white rounded-lg hover:bg-indigo-700">
            <Plus size={11} /> Book
          </button>
          <button
            onClick={e => { e.stopPropagation(); onUnshare(); }}
            className="p-1 text-gray-400 hover:text-red-500">
            <Trash2 size={14} />
          </button>
        </div>
      </div>

      {/* Expanded detail */}
      {expanded && (
        <div className="border-t border-gray-100 px-4 py-3 space-y-3 bg-white">
          {resource.description && (
            <p className="text-xs text-gray-500">{resource.description}</p>
          )}

          {showForm && (
            <BookingForm onSave={handleBook} onCancel={() => setShowForm(false)} />
          )}

          {active.length === 0 ? (
            <p className="text-xs text-gray-400 italic py-2">No active bookings.</p>
          ) : (
            <div className="space-y-2">
              {active.map(b => {
                const isNow = new Date(b.start_time) <= now && new Date(b.end_time) >= now;
                return (
                  <div key={b.id}
                    className={`flex items-start justify-between p-3 rounded-lg border text-sm ${
                      isNow ? 'bg-green-50 border-green-200' : 'bg-white border-gray-100'
                    }`}>
                    <div className="min-w-0">
                      <p className="font-medium text-gray-800">{b.title}</p>
                      <div className="flex items-center gap-3 mt-1 text-xs text-gray-400">
                        <span className="flex items-center gap-1">
                          <Clock size={11} />{fmtDt(b.start_time)} → {fmtDt(b.end_time)}
                        </span>
                        <span className="flex items-center gap-1">
                          <User size={11} />{b.booked_by_user_id.slice(0, 8)}…
                        </span>
                      </div>
                      {b.notes && <p className="text-xs text-gray-400 mt-0.5">{b.notes}</p>}
                    </div>
                    <button onClick={() => handleCancel(b.id)}
                      className="ml-3 flex-shrink-0 text-gray-400 hover:text-red-500">
                      <X size={14} />
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// ── AddResourceForm ───────────────────────────────────────────────────────────

interface AddResourceFormProps {
  accounts: CloudAccount[];
  onAdd: (body: bookingApi.ShareableResourceCreate) => Promise<void>;
  onCancel: () => void;
}

function AddResourceForm({ accounts, onAdd, onCancel }: AddResourceFormProps) {
  const [accountId,  setAccountId]  = useState(accounts[0]?.id ?? '');
  const [resourceId, setResourceId] = useState('');
  const [resType,    setResType]    = useState('ec2_instance');
  const [name,       setName]       = useState('');
  const [desc,       setDesc]       = useState('');
  const [saving,     setSaving]     = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim() || !resourceId.trim() || !accountId) return;
    setSaving(true);
    try {
      await onAdd({
        cloud_account_id: accountId,
        resource_id:      resourceId.trim(),
        resource_type:    resType,
        name:             name.trim(),
        description:      desc.trim() || undefined,
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={submit} className="border border-gray-200 rounded-xl p-4 bg-gray-50 space-y-3">
      <div className="grid grid-cols-2 gap-3">
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">Cloud account</label>
          <select value={accountId} onChange={e => setAccountId(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none">
            {accounts.map(a => <option key={a.id} value={a.id}>{a.alias} ({a.cloud_type})</option>)}
          </select>
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">Resource type</label>
          <select value={resType} onChange={e => setResType(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none">
            {['ec2_instance','rds_instance','gce_instance','azure_vm','volume','cluster','other'].map(t =>
              <option key={t} value={t}>{t}</option>
            )}
          </select>
        </div>
        <div className="col-span-2">
          <label className="block text-xs font-medium text-gray-700 mb-1">Resource ID</label>
          <input value={resourceId} onChange={e => setResourceId(e.target.value)} required
            placeholder="e.g. i-0abc123 or /subscriptions/…"
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none" />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">Display name *</label>
          <input value={name} onChange={e => setName(e.target.value)} required
            placeholder="e.g. GPU cluster A"
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none" />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-700 mb-1">Description</label>
          <input value={desc} onChange={e => setDesc(e.target.value)}
            placeholder="Optional"
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-indigo-500 outline-none" />
        </div>
      </div>
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onCancel}
          className="px-3 py-1.5 text-sm border border-gray-300 rounded-lg text-gray-700 hover:bg-gray-50">
          Cancel
        </button>
        <button type="submit" disabled={saving || !name.trim() || !resourceId.trim()}
          className="px-3 py-1.5 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700 disabled:opacity-50">
          {saving ? 'Adding…' : 'Add resource'}
        </button>
      </div>
    </form>
  );
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function ResourceBookingPage() {
  const [resources, setResources] = useState<bookingApi.ShareableResource[]>([]);
  const [accounts,  setAccounts]  = useState<CloudAccount[]>([]);
  const [showAdd,   setShowAdd]   = useState(false);
  const [loading,   setLoading]   = useState(true);

  const load = useCallback(async () => {
    const [res, accts] = await Promise.all([
      bookingApi.listShareableResources(),
      settingsApi.listPersonalCloudAccounts().catch(() => [] as CloudAccount[]),
    ]);
    setResources(res);
    setAccounts(accts);
    setLoading(false);
  }, []);

  useEffect(() => { load(); }, [load]);

  async function handleAdd(body: bookingApi.ShareableResourceCreate) {
    await bookingApi.createShareableResource(body);
    setShowAdd(false);
    load();
  }

  async function handleUnshare(resourceId: string) {
    if (!confirm('Remove this resource from the booking system? Existing bookings will be cancelled.')) return;
    await bookingApi.deleteShareableResource(resourceId);
    load();
  }

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <CalendarDays size={24} className="text-indigo-600" />
          <div>
            <h1 className="text-2xl font-bold text-gray-900">Resource Booking</h1>
            <p className="text-sm text-gray-500">Reserve shared cloud resources for exclusive time windows</p>
          </div>
        </div>
        <button
          onClick={() => setShowAdd(v => !v)}
          className="flex items-center gap-2 px-4 py-2 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700">
          <Plus size={14} /> Add resource
        </button>
      </div>

      {showAdd && accounts.length > 0 && (
        <AddResourceForm accounts={accounts} onAdd={handleAdd} onCancel={() => setShowAdd(false)} />
      )}
      {showAdd && accounts.length === 0 && (
        <p className="text-sm text-gray-500 p-4 bg-yellow-50 border border-yellow-200 rounded-lg">
          No connected cloud accounts. <a href="/settings" className="text-indigo-600 hover:underline">Add one in Settings.</a>
        </p>
      )}

      {loading ? (
        <div className="flex justify-center py-12">
          <div className="w-6 h-6 border-2 border-indigo-400 border-t-transparent rounded-full animate-spin" />
        </div>
      ) : resources.length === 0 ? (
        <div className="text-center py-16 text-gray-400">
          <CalendarDays size={40} className="mx-auto mb-3 opacity-30" />
          <p className="text-sm">No shareable resources yet.</p>
          <p className="text-xs mt-1">Add a resource above to let team members book it.</p>
        </div>
      ) : (
        <div className="space-y-3">
          {resources.map(r => (
            <ResourcePanel key={r.id} resource={r} onUnshare={() => handleUnshare(r.id)} />
          ))}
        </div>
      )}
    </div>
  );
}
