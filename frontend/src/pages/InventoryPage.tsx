import { useCallback, useEffect, useState } from 'react';
import * as inventoryApi from '../api/inventoryApi';
import * as poolsApi from '../api/poolsApi';
import { listMyDestinations, type AlertDestinationOption } from '../api/notificationsApi';

const CLOUD_TYPES = ['aws', 'azure', 'gcp'];
const RESOURCE_TYPES = [
  'ec2_instance', 'ebs_volume', 'rds_instance', 's3_bucket', 'lambda_function',
  'nat_gateway', 'ecs_cluster', 'dynamodb_table', 'sqs_queue', 'sns_topic',
  'api_gateway', 'cloudwatch_log_group', 'redshift_cluster', 'route53_zone',
  'virtual_machine', 'volume', 'storage_account', 'key_vault', 'app_service',
  'load_balancer', 'sql_database', 'aks_cluster', 'gce_instance', 'gcs_bucket',
  'cloud_sql', 'cloud_function', 'bigquery_dataset', 'pubsub_topic', 'cloud_run',
];
const TAG_OPS = [
  { value: 'is',       label: 'IS' },
  { value: 'is_not',   label: 'IS NOT' },
  { value: 'contains', label: 'CONTAINS' },
  { value: 'is_empty', label: 'IS EMPTY' },
] as const;
type TagOp = typeof TAG_OPS[number]['value'];

function Badge({ color, label }: { color: string; label: string }) {
  return (
    <span
      className="inline-block text-xs font-medium px-2 py-0.5 rounded-full"
      style={{ background: color + '22', color }}
    >
      {label}
    </span>
  );
}

function CloudBadge({ cloud }: { cloud: string }) {
  const colors: Record<string, string> = { aws: '#f59e0b', azure: '#3b82f6', gcp: '#10b981' };
  return <Badge color={colors[cloud] ?? '#6b7280'} label={cloud.toUpperCase()} />;
}

// ── Tag dialog ────────────────────────────────────────────────────────────────

interface TagDialogProps {
  count: number;
  onClose: () => void;
  onApply: (tags: Record<string, string>, op: 'add' | 'remove' | 'replace') => Promise<void>;
}

function TagDialog({ count, onClose, onApply }: TagDialogProps) {
  const [op, setOp] = useState<'add' | 'remove' | 'replace'>('add');
  const [pairs, setPairs] = useState<{ key: string; value: string }[]>([{ key: '', value: '' }]);
  const [applying, setApplying] = useState(false);

  const addPair = () => setPairs(p => [...p, { key: '', value: '' }]);
  const removePair = (i: number) => setPairs(p => p.filter((_, idx) => idx !== i));
  const setKey = (i: number, v: string) =>
    setPairs(p => p.map((x, idx) => idx === i ? { ...x, key: v } : x));
  const setVal = (i: number, v: string) =>
    setPairs(p => p.map((x, idx) => idx === i ? { ...x, value: v } : x));

  const handleApply = async () => {
    const tags: Record<string, string> = {};
    for (const p of pairs) {
      if (p.key.trim()) tags[p.key.trim()] = p.value.trim();
    }
    if (Object.keys(tags).length === 0) return;
    setApplying(true);
    try {
      await onApply(tags, op);
      onClose();
    } finally {
      setApplying(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40">
      <div className="bg-white rounded-xl shadow-2xl w-full max-w-md p-6 space-y-4">
        <h3 className="text-base font-semibold text-gray-900">
          Tag {count} resource{count !== 1 ? 's' : ''}
        </h3>

        <div>
          <label className="text-xs font-medium text-gray-600 block mb-1.5">Operation</label>
          <div className="flex gap-2">
            {(['add', 'remove', 'replace'] as const).map(o => (
              <button
                key={o}
                onClick={() => setOp(o)}
                className={`px-3 py-1.5 rounded text-sm font-medium capitalize transition-colors ${
                  op === o
                    ? 'bg-indigo-600 text-white'
                    : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                }`}
              >
                {o}
              </button>
            ))}
          </div>
          <p className="text-xs text-gray-400 mt-1.5">
            {op === 'add' && 'Merge new tags into existing ones.'}
            {op === 'remove' && 'Remove the listed keys from existing tags.'}
            {op === 'replace' && 'Overwrite all existing tags with exactly these.'}
          </p>
        </div>

        <div className="space-y-2">
          <label className="text-xs font-medium text-gray-600">Tag key / value pairs</label>
          {pairs.map((p, i) => (
            <div key={i} className="flex gap-2">
              <input
                value={p.key}
                onChange={e => setKey(i, e.target.value)}
                placeholder="Key"
                className="input-base text-sm flex-1"
              />
              {op !== 'remove' && (
                <input
                  value={p.value}
                  onChange={e => setVal(i, e.target.value)}
                  placeholder="Value"
                  className="input-base text-sm flex-1"
                />
              )}
              {pairs.length > 1 && (
                <button onClick={() => removePair(i)} className="text-gray-400 hover:text-red-500 px-1">
                  ×
                </button>
              )}
            </div>
          ))}
          <button onClick={addPair} className="text-xs text-indigo-600 hover:underline">
            + Add another key
          </button>
        </div>

        <div className="flex gap-2 pt-2">
          <button onClick={onClose} className="btn-secondary text-sm flex-1">
            Cancel
          </button>
          <button
            onClick={handleApply}
            disabled={applying}
            className="btn-primary text-sm flex-1"
          >
            {applying ? 'Applying…' : `Apply to ${count}`}
          </button>
        </div>
      </div>
    </div>
  );
}

// ── Tag pill display ──────────────────────────────────────────────────────────

function TagPills({ tags }: { tags: Record<string, string> }) {
  const entries = Object.entries(tags);
  if (entries.length === 0) return <span className="text-gray-300 text-xs">—</span>;
  const visible = entries.slice(0, 3);
  const rest = entries.length - visible.length;
  return (
    <div className="flex flex-wrap gap-1">
      {visible.map(([k, v]) => (
        <span key={k} className="text-xs bg-gray-100 text-gray-600 px-1.5 py-0.5 rounded font-mono">
          {k}={v}
        </span>
      ))}
      {rest > 0 && (
        <span className="text-xs text-gray-400">+{rest}</span>
      )}
    </div>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

const PAGE_SIZE = 50;

export default function InventoryPage() {
  const [pools, setPools] = useState<poolsApi.Pool[]>([]);
  const [resources, setResources] = useState<inventoryApi.InventoryResource[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);

  // Filters
  const [poolId, setPoolId] = useState('');
  const [resourceType, setResourceType] = useState('');
  const [cloudType, setCloudType] = useState('');
  const [search, setSearch] = useState('');
  const [tagKey, setTagKey] = useState('');
  const [tagOp, setTagOp] = useState<TagOp>('is');
  const [tagValue, setTagValue] = useState('');
  const [page, setPage] = useState(0);

  // Selection
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [showTagDialog, setShowTagDialog] = useState(false);
  const [tagResult, setTagResult] = useState<{ tagged: number; failed: number } | null>(null);

  // Saved views
  const [views, setViews] = useState<inventoryApi.SavedView[]>([]);
  const [showViews, setShowViews] = useState(false);
  const [newViewName, setNewViewName] = useState('');
  const [viewsLoading, setViewsLoading] = useState(false);

  // Count alerts
  const [alerts, setAlerts] = useState<inventoryApi.CountAlert[]>([]);
  const [showAlerts, setShowAlerts] = useState(false);
  const [alertResult, setAlertResult] = useState<Record<string, { triggered: boolean; count: number }>>({});
  const [showNewAlert, setShowNewAlert] = useState(false);
  const [newAlert, setNewAlert] = useState({
    name: '', threshold: 1, operator: 'gt',
    resource_type: '', cloud_type: '', destination: '', dest_type: 'email',
  });
  const [alertSaving, setAlertSaving] = useState(false);
  const [savedDestinations, setSavedDestinations] = useState<AlertDestinationOption[]>([]);
  const [selectedDestId, setSelectedDestId] = useState<string>('__custom__');

  const fetchResources = useCallback(async () => {
    setLoading(true);
    setSelected(new Set());
    try {
      const params: Parameters<typeof inventoryApi.listResources>[0] = {
        pool_id: poolId || undefined,
        resource_type: resourceType || undefined,
        cloud_type: cloudType || undefined,
        search: search || undefined,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      };
      if (tagKey && tagOp) {
        params.tag_key = tagKey;
        params.tag_op = tagOp;
        if (tagOp !== 'is_empty') params.tag_value = tagValue || undefined;
      }
      const data = await inventoryApi.listResources(params);
      setResources(data.items);
      setTotal(data.total);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [poolId, resourceType, cloudType, search, tagKey, tagOp, tagValue, page]);

  useEffect(() => {
    poolsApi.listPools().then(setPools).catch(() => {});
    inventoryApi.listViews().then(setViews).catch(() => {});
    inventoryApi.listAlerts().then(setAlerts).catch(() => {});
    listMyDestinations().then(setSavedDestinations).catch(() => {});
  }, []);

  useEffect(() => { fetchResources(); }, [fetchResources]);

  // ── Selection helpers ──
  const toggleOne = (id: string) =>
    setSelected(prev => {
      const next = new Set(prev);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });

  const toggleAll = () => {
    if (selected.size === resources.length) {
      setSelected(new Set());
    } else {
      setSelected(new Set(resources.map(r => r.id)));
    }
  };

  // ── Bulk tag handler ──
  const handleBulkTag = async (tags: Record<string, string>, op: 'add' | 'remove' | 'replace') => {
    const allAssignmentIds = resources
      .filter(r => selected.has(r.id))
      .flatMap(r => r.assignment_ids);
    const result = await inventoryApi.bulkTagResources({
      assignment_ids: allAssignmentIds,
      tags,
      operation: op,
    });
    setTagResult({ tagged: result.tagged, failed: result.failed });
    await fetchResources();
  };

  // ── Saved views ──
  const applyView = (v: inventoryApi.SavedView) => {
    for (const f of v.filters) {
      if (f.field === 'pool_id') setPoolId(f.value);
      if (f.field === 'resource_type') setResourceType(f.value);
      if (f.field === 'cloud_type') setCloudType(f.value);
      if (f.field === 'search') setSearch(f.value);
      if (f.field === 'tag_key') setTagKey(f.value);
      if (f.field === 'tag_op') setTagOp(f.value as TagOp);
      if (f.field === 'tag_value') setTagValue(f.value);
    }
    setPage(0);
    setShowViews(false);
  };

  const saveCurrentView = async () => {
    if (!newViewName.trim()) return;
    setViewsLoading(true);
    const filters: inventoryApi.ViewFilter[] = [];
    if (poolId) filters.push({ field: 'pool_id', operator: 'eq', value: poolId });
    if (resourceType) filters.push({ field: 'resource_type', operator: 'eq', value: resourceType });
    if (cloudType) filters.push({ field: 'cloud_type', operator: 'eq', value: cloudType });
    if (search) filters.push({ field: 'search', operator: 'contains', value: search });
    if (tagKey) {
      filters.push({ field: 'tag_key', operator: 'eq', value: tagKey });
      filters.push({ field: 'tag_op', operator: 'eq', value: tagOp });
      if (tagValue) filters.push({ field: 'tag_value', operator: 'eq', value: tagValue });
    }
    try {
      const v = await inventoryApi.createView({ name: newViewName.trim(), filters });
      setViews(prev => [...prev, v]);
      setNewViewName('');
    } finally {
      setViewsLoading(false);
    }
  };

  const deleteView = async (id: string) => {
    await inventoryApi.deleteView(id);
    setViews(prev => prev.filter(v => v.id !== id));
  };

  // ── Count alerts ──
  const checkAlert = async (id: string) => {
    const r = await inventoryApi.checkAlert(id);
    setAlertResult(prev => ({ ...prev, [id]: r }));
  };

  const deleteAlert = async (id: string) => {
    await inventoryApi.deleteAlert(id);
    setAlerts(prev => prev.filter(a => a.id !== id));
  };

  const saveAlert = async () => {
    if (!newAlert.name.trim() || !newAlert.destination.trim()) return;
    setAlertSaving(true);
    try {
      const created = await inventoryApi.createAlert({
        name: newAlert.name.trim(),
        threshold: newAlert.threshold,
        operator: newAlert.operator,
        destination: newAlert.destination.trim(),
        dest_type: newAlert.dest_type,
        resource_type: newAlert.resource_type || undefined,
        cloud_type: newAlert.cloud_type || undefined,
      });
      setAlerts(prev => [...prev, created]);
      setNewAlert({ name: '', threshold: 1, operator: 'gt', resource_type: '', cloud_type: '', destination: '', dest_type: 'email' });
      setShowNewAlert(false);
    } finally {
      setAlertSaving(false);
    }
  };

  const handleExport = () => {
    const url = inventoryApi.exportCsv({
      pool_id: poolId || undefined,
      resource_type: resourceType || undefined,
      cloud_type: cloudType || undefined,
    });
    const a = document.createElement('a');
    a.href = url;
    a.download = 'resource_inventory.csv';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  };

  const clearTagFilter = () => { setTagKey(''); setTagValue(''); setPage(0); };

  const totalPages = Math.ceil(total / PAGE_SIZE);

  return (
    <div className="p-6 space-y-5">
      {/* Tag dialog */}
      {showTagDialog && (
        <TagDialog
          count={selected.size}
          onClose={() => setShowTagDialog(false)}
          onApply={handleBulkTag}
        />
      )}

      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-gray-900">Resource Inventory</h1>
          <p className="text-sm text-gray-500 mt-0.5">{total.toLocaleString()} resources across all pools</p>
        </div>
        <div className="flex gap-2">
          {selected.size > 0 && (
            <button
              onClick={() => setShowTagDialog(true)}
              className="btn-primary text-sm"
            >
              Tag selected ({selected.size})
            </button>
          )}
          <button
            onClick={() => { setShowViews(v => !v); setShowAlerts(false); }}
            className="btn-secondary text-sm"
          >
            Saved views ({views.length})
          </button>
          <button
            onClick={() => { setShowAlerts(a => !a); setShowViews(false); }}
            className="btn-secondary text-sm"
          >
            Count alerts ({alerts.length})
          </button>
          <button onClick={handleExport} className="btn-secondary text-sm">
            Export CSV
          </button>
        </div>
      </div>

      {/* Tag result banner */}
      {tagResult && (
        <div className={`rounded-lg px-4 py-2.5 text-sm font-medium flex items-center justify-between ${
          tagResult.failed > 0 ? 'bg-yellow-50 text-yellow-800' : 'bg-green-50 text-green-800'
        }`}>
          <span>
            {tagResult.tagged} resource{tagResult.tagged !== 1 ? 's' : ''} tagged successfully
            {tagResult.failed > 0 && ` · ${tagResult.failed} failed`}
          </span>
          <button onClick={() => setTagResult(null)} className="opacity-60 hover:opacity-100 text-lg leading-none">×</button>
        </div>
      )}

      {/* Saved views panel */}
      {showViews && (
        <div className="card-base p-4 space-y-3">
          <h3 className="text-sm font-semibold text-gray-700">Saved views</h3>
          {views.length === 0 && <p className="text-xs text-gray-400">No saved views yet.</p>}
          <div className="space-y-1.5">
            {views.map(v => (
              <div key={v.id} className="flex items-center justify-between bg-gray-50 rounded px-3 py-2">
                <button onClick={() => applyView(v)} className="text-sm text-indigo-600 hover:underline font-medium">
                  {v.name}
                </button>
                <button onClick={() => deleteView(v.id)} className="text-xs text-red-400 hover:text-red-600">
                  Remove
                </button>
              </div>
            ))}
          </div>
          <div className="flex gap-2 pt-1">
            <input
              value={newViewName}
              onChange={e => setNewViewName(e.target.value)}
              placeholder="View name…"
              className="input-base text-sm flex-1"
            />
            <button
              onClick={saveCurrentView}
              disabled={viewsLoading || !newViewName.trim()}
              className="btn-primary text-sm"
            >
              Save current filters
            </button>
          </div>
        </div>
      )}

      {/* Count alerts panel */}
      {showAlerts && (
        <div className="card-base p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-gray-700">Resource count alerts</h3>
            <button
              onClick={() => setShowNewAlert(v => !v)}
              className="btn-primary text-xs px-3 py-1"
            >
              {showNewAlert ? 'Cancel' : '+ New alert'}
            </button>
          </div>

          {/* New alert form */}
          {showNewAlert && (
            <div className="bg-gray-50 rounded-lg p-4 space-y-3 border border-gray-200">
              <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">New alert</p>
              <div className="grid grid-cols-2 gap-2">
                <div className="col-span-2">
                  <label className="text-xs text-gray-500 block mb-1">Alert name</label>
                  <input
                    value={newAlert.name}
                    onChange={e => setNewAlert(a => ({ ...a, name: e.target.value }))}
                    placeholder="e.g. Too many EC2 instances"
                    className="input-base text-sm w-full"
                  />
                </div>
                <div>
                  <label className="text-xs text-gray-500 block mb-1">Operator</label>
                  <select
                    value={newAlert.operator}
                    onChange={e => setNewAlert(a => ({ ...a, operator: e.target.value }))}
                    className="input-base text-sm w-full"
                  >
                    <option value="gt">Greater than (&gt;)</option>
                    <option value="gte">Greater or equal (≥)</option>
                    <option value="lt">Less than (&lt;)</option>
                    <option value="lte">Less or equal (≤)</option>
                  </select>
                </div>
                <div>
                  <label className="text-xs text-gray-500 block mb-1">Threshold</label>
                  <input
                    type="number"
                    min={0}
                    value={newAlert.threshold}
                    onChange={e => setNewAlert(a => ({ ...a, threshold: Number(e.target.value) }))}
                    className="input-base text-sm w-full"
                  />
                </div>
                <div>
                  <label className="text-xs text-gray-500 block mb-1">Resource type (optional)</label>
                  <select
                    value={newAlert.resource_type}
                    onChange={e => setNewAlert(a => ({ ...a, resource_type: e.target.value }))}
                    className="input-base text-sm w-full"
                  >
                    <option value="">Any</option>
                    {RESOURCE_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
                  </select>
                </div>
                <div>
                  <label className="text-xs text-gray-500 block mb-1">Cloud (optional)</label>
                  <select
                    value={newAlert.cloud_type}
                    onChange={e => setNewAlert(a => ({ ...a, cloud_type: e.target.value }))}
                    className="input-base text-sm w-full"
                  >
                    <option value="">Any</option>
                    {CLOUD_TYPES.map(c => <option key={c} value={c}>{c.toUpperCase()}</option>)}
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="text-xs text-gray-500 block mb-1">Notify via</label>
                  <select
                    value={selectedDestId}
                    onChange={e => {
                      const val = e.target.value;
                      setSelectedDestId(val);
                      if (val !== '__custom__') {
                        const d = savedDestinations.find(d => d.id === val);
                        if (d) setNewAlert(a => ({ ...a, destination: d.destination, dest_type: d.type }));
                      } else {
                        setNewAlert(a => ({ ...a, destination: '', dest_type: 'email' }));
                      }
                    }}
                    className="input-base text-sm w-full"
                  >
                    {savedDestinations.length > 0 && (
                      <optgroup label="Saved destinations">
                        {savedDestinations.map(d => (
                          <option key={d.id} value={d.id}>
                            {d.type === 'webhook' ? '🔗' : '✉'} {d.destination}
                          </option>
                        ))}
                      </optgroup>
                    )}
                    <option value="__custom__">— Enter manually —</option>
                  </select>
                </div>
                {selectedDestId === '__custom__' && (
                  <>
                    <div>
                      <label className="text-xs text-gray-500 block mb-1">Type</label>
                      <select
                        value={newAlert.dest_type}
                        onChange={e => setNewAlert(a => ({ ...a, dest_type: e.target.value }))}
                        className="input-base text-sm w-full"
                      >
                        <option value="email">Email</option>
                        <option value="webhook">Webhook</option>
                      </select>
                    </div>
                    <div>
                      <label className="text-xs text-gray-500 block mb-1">
                        {newAlert.dest_type === 'webhook' ? 'Webhook URL' : 'Email address'}
                      </label>
                      <input
                        value={newAlert.destination}
                        onChange={e => setNewAlert(a => ({ ...a, destination: e.target.value }))}
                        placeholder={newAlert.dest_type === 'webhook' ? 'https://…' : 'you@example.com'}
                        className="input-base text-sm w-full"
                      />
                    </div>
                  </>
                )}
              </div>
              <button
                onClick={saveAlert}
                disabled={alertSaving || !newAlert.name.trim() || !newAlert.destination.trim()}
                className="btn-primary text-sm disabled:opacity-40"
              >
                {alertSaving ? 'Saving…' : 'Create alert'}
              </button>
            </div>
          )}

          {/* Existing alerts */}
          {alerts.length === 0 && !showNewAlert && (
            <p className="text-xs text-gray-400">No alerts configured. Click "+ New alert" to create one.</p>
          )}
          <div className="space-y-2">
            {alerts.map(a => (
              <div key={a.id} className="flex items-center justify-between bg-gray-50 rounded px-3 py-2">
                <div className="text-sm">
                  <span className="font-medium text-gray-800">{a.name}</span>
                  <span className="text-gray-500 ml-2">
                    count {a.operator} {a.threshold}
                    {a.resource_type && ` · ${a.resource_type}`}
                    {a.cloud_type && ` · ${a.cloud_type.toUpperCase()}`}
                    {` · ${a.dest_type === 'webhook' ? '🔗' : '✉'} ${a.destination}`}
                  </span>
                  {alertResult[a.id] && (
                    <span className={`ml-2 font-medium ${alertResult[a.id].triggered ? 'text-red-600' : 'text-green-600'}`}>
                      → {alertResult[a.id].count} ({alertResult[a.id].triggered ? 'FIRED' : 'ok'})
                    </span>
                  )}
                </div>
                <div className="flex gap-2">
                  <button onClick={() => checkAlert(a.id)} className="text-xs text-indigo-600 hover:underline">
                    Check now
                  </button>
                  <button onClick={() => deleteAlert(a.id)} className="text-xs text-red-400 hover:text-red-600">
                    Delete
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Filters */}
      <div className="card-base p-4 space-y-3">
        {/* Row 1 — standard filters */}
        <div className="flex flex-wrap gap-3">
          <select
            value={poolId}
            onChange={e => { setPoolId(e.target.value); setPage(0); }}
            className="input-base text-sm"
          >
            <option value="">All pools</option>
            {pools.map(p => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>

          <select
            value={cloudType}
            onChange={e => { setCloudType(e.target.value); setPage(0); }}
            className="input-base text-sm"
          >
            <option value="">All clouds</option>
            {CLOUD_TYPES.map(c => <option key={c} value={c}>{c.toUpperCase()}</option>)}
          </select>

          <select
            value={resourceType}
            onChange={e => { setResourceType(e.target.value); setPage(0); }}
            className="input-base text-sm"
          >
            <option value="">All types</option>
            {RESOURCE_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
          </select>

          <input
            value={search}
            onChange={e => { setSearch(e.target.value); setPage(0); }}
            placeholder="Search by name or ID…"
            className="input-base text-sm flex-1 min-w-48"
          />

          <button
            onClick={() => {
              setPoolId(''); setCloudType(''); setResourceType('');
              setSearch(''); clearTagFilter(); setPage(0);
            }}
            className="btn-secondary text-sm"
          >
            Clear
          </button>
        </div>

        {/* Row 2 — tag filter */}
        <div className="flex flex-wrap gap-2 items-center">
          <span className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Tag filter:</span>
          <input
            value={tagKey}
            onChange={e => setTagKey(e.target.value)}
            placeholder="Tag key"
            className="input-base text-sm w-36"
          />
          <select
            value={tagOp}
            onChange={e => setTagOp(e.target.value as TagOp)}
            className="input-base text-sm w-32"
          >
            {TAG_OPS.map(o => (
              <option key={o.value} value={o.value}>{o.label}</option>
            ))}
          </select>
          {tagOp !== 'is_empty' && (
            <input
              value={tagValue}
              onChange={e => setTagValue(e.target.value)}
              placeholder="Value"
              className="input-base text-sm w-40"
            />
          )}
          <button
            onClick={() => { setPage(0); fetchResources(); }}
            disabled={!tagKey}
            className="btn-primary text-sm disabled:opacity-40"
          >
            Apply
          </button>
          {tagKey && (
            <button onClick={clearTagFilter} className="text-xs text-gray-400 hover:text-gray-600">
              Clear tag filter
            </button>
          )}
        </div>
      </div>

      {/* Table */}
      <div className="card-base overflow-hidden">
        {loading ? (
          <div className="p-10 text-center text-sm text-gray-400">Loading…</div>
        ) : resources.length === 0 ? (
          <div className="p-10 text-center text-sm text-gray-400">No resources found.</div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-gray-100 bg-gray-50">
                <th className="px-3 py-3 w-8">
                  <input
                    type="checkbox"
                    checked={selected.size === resources.length && resources.length > 0}
                    onChange={toggleAll}
                    className="rounded"
                  />
                </th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Resource</th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Type</th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Cloud</th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Account</th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Pool</th>
                <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Tags</th>
                <th className="text-right px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wide">Monthly cost</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-50">
              {resources.map(r => (
                <tr
                  key={r.id}
                  className={`hover:bg-gray-50 transition-colors ${selected.has(r.id) ? 'bg-indigo-50' : ''}`}
                >
                  <td className="px-3 py-3">
                    <input
                      type="checkbox"
                      checked={selected.has(r.id)}
                      onChange={() => toggleOne(r.id)}
                      className="rounded"
                    />
                  </td>
                  <td className="px-4 py-3">
                    <div className="font-medium text-gray-900 truncate max-w-56" title={r.resource_name}>
                      {r.resource_name}
                    </div>
                    <div className="text-xs text-gray-400 truncate max-w-56 font-mono" title={r.resource_id}>
                      {r.resource_id}
                    </div>
                  </td>
                  <td className="px-4 py-3 text-gray-600 text-xs">{r.resource_type}</td>
                  <td className="px-4 py-3">
                    {r.cloud_type !== '—' ? <CloudBadge cloud={r.cloud_type} /> : <span className="text-gray-400">—</span>}
                  </td>
                  <td className="px-4 py-3 text-gray-600 text-xs">{r.account_alias}</td>
                  <td className="px-4 py-3">
                    <div className="flex flex-wrap gap-1">
                      {r.pools.map(p => (
                        <Badge key={p.id} color={p.color} label={p.name} />
                      ))}
                    </div>
                  </td>
                  <td className="px-4 py-3 max-w-48">
                    <TagPills tags={r.tags ?? {}} />
                  </td>
                  <td className="px-4 py-3 text-right font-mono text-xs">
                    {r.cost_usd != null ? (
                      <span className="text-gray-700">${r.cost_usd.toFixed(2)}</span>
                    ) : (
                      <span
                        className="text-gray-300 cursor-help"
                        title="Cost data not available — either zero spend in the last 30 days, or this resource type is not covered by the billing API"
                      >
                        —
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {/* Pagination */}
        {totalPages > 1 && (
          <div className="flex items-center justify-between px-4 py-3 border-t border-gray-100 bg-gray-50">
            <span className="text-xs text-gray-500">
              Showing {page * PAGE_SIZE + 1}–{Math.min((page + 1) * PAGE_SIZE, total)} of {total.toLocaleString()}
              {selected.size > 0 && ` · ${selected.size} selected`}
            </span>
            <div className="flex gap-1">
              <button
                onClick={() => setPage(p => Math.max(0, p - 1))}
                disabled={page === 0}
                className="btn-secondary text-xs px-3 py-1 disabled:opacity-40"
              >
                Prev
              </button>
              <button
                onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}
                disabled={page >= totalPages - 1}
                className="btn-secondary text-xs px-3 py-1 disabled:opacity-40"
              >
                Next
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
