import React, { useEffect, useState, useCallback } from 'react';
import {
  Plus, Trash2, ChevronRight, ChevronDown, Tag, Server, Cloud,
  DollarSign, AlertTriangle, Edit2, X, Check, Layers, RefreshCw,
} from 'lucide-react';
import {
  listPools, createPool, updatePool, deletePool,
  listRules, createRule, deleteRule,
  listAssignments, assignResource, removeAssignment,
  getChargeback, syncPoolResources,
  Pool, PoolRule, PoolAssignment, ChargebackEntry, RuleCreate, AssignmentCreate, SyncResult,
} from '../api/poolsApi';
import {
  listUnitMetrics, upsertUnitMetric, deleteUnitMetric, getUnitEconomics,
  UnitMetric, UnitEconomicsEntry,
} from '../api/unitMetricsApi';
import { listPersonalCloudAccounts } from '../api/settingsApi';
import { CloudAccount } from '../types/settings';

const COLORS = [
  '#6366f1', '#0ea5e9', '#10b981', '#f59e0b',
  '#ef4444', '#8b5cf6', '#ec4899', '#14b8a6',
];

const CLOUD_TYPES = ['aws', 'azure', 'gcp', 'kubernetes'];

function fmt(n: number) {
  return n.toLocaleString('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// ── Budget bar ────────────────────────────────────────────────────────────────

function BudgetBar({ pct }: { pct: number }) {
  const clamped = Math.min(pct, 100);
  const color   = pct >= 100 ? 'bg-red-500' : pct >= 80 ? 'bg-amber-400' : 'bg-emerald-500';
  return (
    <div className="mt-1">
      <div className="flex justify-between text-xs text-gray-500 mb-0.5">
        <span>{pct.toFixed(0)}% of budget</span>
        {pct >= 100 && <span className="text-red-500 font-semibold">Over budget</span>}
      </div>
      <div className="h-1.5 bg-gray-100 rounded-full overflow-hidden">
        <div className={`h-full rounded-full ${color}`} style={{ width: `${clamped}%` }} />
      </div>
    </div>
  );
}

// ── Rule badge ────────────────────────────────────────────────────────────────

function RuleBadge({ rule, onDelete }: { rule: PoolRule; onDelete: () => void }) {
  const icons: Record<string, React.ReactNode> = {
    tag:          <Tag className="w-3 h-3" />,
    account:      <Server className="w-3 h-3" />,
    cloud_type:   <Cloud className="w-3 h-3" />,
    name_pattern: <Layers className="w-3 h-3" />,
  };
  const labels: Record<string, string> = {
    tag:          `tag: ${rule.tag_key}=${rule.tag_value}`,
    account:      `account: ${rule.account_id?.slice(0, 8)}…`,
    cloud_type:   `cloud: ${rule.cloud_type}`,
    name_pattern: `pattern: ${rule.name_pattern}`,
  };
  return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 bg-indigo-50 text-indigo-700
      rounded-full text-xs font-medium border border-indigo-100">
      {icons[rule.rule_type]}
      {labels[rule.rule_type]}
      <button onClick={onDelete} className="ml-0.5 hover:text-red-600">
        <X className="w-3 h-3" />
      </button>
    </span>
  );
}

// ── New pool form ─────────────────────────────────────────────────────────────

interface NewPoolFormProps {
  pools: Pool[];
  onSave: (data: { name: string; description: string; parent_id?: string; monthly_budget_usd?: number; daily_budget_usd?: number; total_budget_usd?: number; color: string }) => void;
  onCancel: () => void;
  initial?: Partial<Pool>;
}

function PoolForm({ pools, onSave, onCancel, initial }: NewPoolFormProps) {
  const [name,        setName]        = useState(initial?.name ?? '');
  const [desc,        setDesc]        = useState(initial?.description ?? '');
  const [parent,      setParent]      = useState(initial?.parent_id ?? '');
  const [budget,      setBudget]      = useState(initial?.monthly_budget_usd?.toString() ?? '');
  const [dailyBudget, setDailyBudget] = useState(initial?.daily_budget_usd?.toString() ?? '');
  const [totalBudget, setTotalBudget] = useState(initial?.total_budget_usd?.toString() ?? '');
  const [color,       setColor]       = useState(initial?.color ?? COLORS[0]);

  return (
    <div className="border border-gray-200 rounded-xl p-4 bg-gray-50 space-y-3">
      <div className="grid grid-cols-2 gap-3">
        <div className="col-span-2">
          <label className="block text-xs font-medium text-gray-600 mb-1">Pool name *</label>
          <input
            value={name}
            onChange={e => setName(e.target.value)}
            placeholder="e.g. Engineering"
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
        </div>
        <div className="col-span-2">
          <label className="block text-xs font-medium text-gray-600 mb-1">Description</label>
          <input
            value={desc}
            onChange={e => setDesc(e.target.value)}
            placeholder="Optional description"
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Parent pool</label>
          <select
            value={parent}
            onChange={e => setParent(e.target.value)}
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400 bg-white"
          >
            <option value="">None (top-level)</option>
            {pools.map(p => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Monthly budget (USD)</label>
          <input type="number" value={budget} onChange={e => setBudget(e.target.value)}
            placeholder="Optional" min={0}
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Daily limit (USD)</label>
          <input type="number" value={dailyBudget} onChange={e => setDailyBudget(e.target.value)}
            placeholder="Optional" min={0}
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
        </div>
        <div>
          <label className="block text-xs font-medium text-gray-600 mb-1">Total cap (USD)</label>
          <input type="number" value={totalBudget} onChange={e => setTotalBudget(e.target.value)}
            placeholder="Optional" min={0}
            className="w-full px-3 py-2 text-sm border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
        </div>
        <div className="col-span-2">
          <label className="block text-xs font-medium text-gray-600 mb-1">Color</label>
          <div className="flex gap-2">
            {COLORS.map(c => (
              <button
                key={c}
                onClick={() => setColor(c)}
                className="w-6 h-6 rounded-full border-2 transition-all"
                style={{ backgroundColor: c, borderColor: color === c ? '#1e293b' : 'transparent' }}
              />
            ))}
          </div>
        </div>
      </div>
      <div className="flex gap-2 justify-end pt-1">
        <button onClick={onCancel}
          className="px-3 py-1.5 text-sm text-gray-600 hover:bg-gray-100 rounded-lg transition-colors">
          Cancel
        </button>
        <button
          onClick={() => {
            if (!name.trim()) return;
            onSave({
              name: name.trim(),
              description: desc.trim(),
              parent_id: parent || undefined,
              monthly_budget_usd: budget      ? parseFloat(budget)      : undefined,
              daily_budget_usd:   dailyBudget ? parseFloat(dailyBudget) : undefined,
              total_budget_usd:   totalBudget ? parseFloat(totalBudget) : undefined,
              color,
            });
          }}
          disabled={!name.trim()}
          className="px-3 py-1.5 text-sm bg-indigo-600 text-white rounded-lg hover:bg-indigo-700
            disabled:opacity-40 transition-colors flex items-center gap-1">
          <Check className="w-3.5 h-3.5" /> Save
        </button>
      </div>
    </div>
  );
}

// ── Add rule form ─────────────────────────────────────────────────────────────

function AddRuleForm({ onAdd, onCancel }: { onAdd: (r: RuleCreate) => void; onCancel: () => void }) {
  const [type,     setType]     = useState<RuleCreate['rule_type']>('tag');
  const [tagKey,   setTagKey]   = useState('');
  const [tagVal,   setTagVal]   = useState('');
  const [accId,    setAccId]    = useState('');
  const [cType,    setCType]    = useState('aws');
  const [pattern,  setPattern]  = useState('');
  const [priority, setPriority] = useState('100');
  const [accounts, setAccounts] = useState<CloudAccount[]>([]);

  useEffect(() => {
    listPersonalCloudAccounts()
      .then(accts => {
        const active = accts.filter(a => a.status === 'active');
        setAccounts(active);
        if (active.length === 1) setAccId(active[0].id);
      })
      .catch(() => {});
  }, []);

  const valid =
    (type === 'tag'          && tagKey.trim() && tagVal.trim()) ||
    (type === 'account'      && accId.trim()) ||
    (type === 'cloud_type'   && cType) ||
    (type === 'name_pattern' && pattern.trim());

  const buildRule = (): RuleCreate => ({
    rule_type:    type,
    tag_key:      type === 'tag' ? tagKey : undefined,
    tag_value:    type === 'tag' ? tagVal : undefined,
    account_id:   type === 'account' ? accId : undefined,
    cloud_type:   type === 'cloud_type' ? cType : undefined,
    name_pattern: type === 'name_pattern' ? pattern : undefined,
    priority:     parseInt(priority) || 100,
  });

  return (
    <div className="border border-dashed border-indigo-200 rounded-lg p-3 bg-indigo-50/40 space-y-2">
      <div className="flex gap-2">
        <select value={type} onChange={e => setType(e.target.value as RuleCreate['rule_type'])}
          className="text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-400">
          <option value="tag">By tag</option>
          <option value="account">By account</option>
          <option value="cloud_type">By cloud type</option>
          <option value="name_pattern">By name pattern</option>
        </select>
        <input type="number" value={priority} onChange={e => setPriority(e.target.value)}
          placeholder="Priority" min={1} max={999}
          className="w-20 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
      </div>

      {type === 'tag' && (
        <div className="flex gap-2">
          <input value={tagKey} onChange={e => setTagKey(e.target.value)} placeholder="Tag key (e.g. team)"
            className="flex-1 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
          <input value={tagVal} onChange={e => setTagVal(e.target.value)} placeholder="Tag value (e.g. engineering)"
            className="flex-1 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        </div>
      )}
      {type === 'account' && (
        accounts.length > 0 ? (
          <select value={accId} onChange={e => setAccId(e.target.value)}
            className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-400">
            <option value="">— select account —</option>
            {accounts.map(a => (
              <option key={a.id} value={a.id}>
                {a.alias} ({a.cloud_type.toUpperCase()})
              </option>
            ))}
          </select>
        ) : (
          <p className="text-xs text-gray-400 italic px-1">
            No active connected accounts found. Connect one in Settings first.
          </p>
        )
      )}
      {type === 'cloud_type' && (
        <select value={cType} onChange={e => setCType(e.target.value)}
          className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-400">
          {CLOUD_TYPES.map(t => <option key={t} value={t}>{t}</option>)}
        </select>
      )}
      {type === 'name_pattern' && (
        <input value={pattern} onChange={e => setPattern(e.target.value)} placeholder="Regex pattern (e.g. prod-.*)"
          className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
      )}

      <div className="flex gap-2 justify-end">
        <button onClick={onCancel}
          className="text-xs px-2 py-1 text-gray-500 hover:bg-gray-100 rounded transition-colors">Cancel</button>
        <button onClick={() => valid && onAdd(buildRule())} disabled={!valid}
          className="text-xs px-2 py-1 bg-indigo-600 text-white rounded hover:bg-indigo-700 disabled:opacity-40 transition-colors">
          Add rule
        </button>
      </div>
    </div>
  );
}

// ── Add resource form ─────────────────────────────────────────────────────────

const RESOURCE_TYPES = [
  // Azure
  { value: 'key_vault',            label: 'Azure Key Vault',            cloud: 'azure' },
  { value: 'container_registry',   label: 'Azure Container Registry',   cloud: 'azure' },
  { value: 'virtual_machine',      label: 'Azure Virtual Machine',      cloud: 'azure' },
  { value: 'storage_account',      label: 'Azure Storage Account',      cloud: 'azure' },
  { value: 'sql_database',         label: 'Azure SQL Database',         cloud: 'azure' },
  { value: 'app_service',          label: 'Azure App Service',          cloud: 'azure' },
  { value: 'aks_cluster',          label: 'Azure Kubernetes Service',   cloud: 'azure' },
  { value: 'load_balancer',        label: 'Azure Load Balancer',        cloud: 'azure' },
  // AWS
  { value: 'ec2_instance',         label: 'AWS EC2 Instance',           cloud: 'aws' },
  { value: 'rds_instance',         label: 'AWS RDS Instance',           cloud: 'aws' },
  { value: 's3_bucket',            label: 'AWS S3 Bucket',              cloud: 'aws' },
  { value: 'lambda_function',      label: 'AWS Lambda Function',        cloud: 'aws' },
  { value: 'eks_cluster',          label: 'AWS EKS Cluster',            cloud: 'aws' },
  { value: 'elasticache',          label: 'AWS ElastiCache',            cloud: 'aws' },
  { value: 'cloudfront',           label: 'AWS CloudFront',             cloud: 'aws' },
  // GCP
  { value: 'gce_instance',         label: 'GCP Compute Instance',       cloud: 'gcp' },
  { value: 'gcs_bucket',           label: 'GCP Cloud Storage',          cloud: 'gcp' },
  { value: 'cloud_sql',            label: 'GCP Cloud SQL',              cloud: 'gcp' },
  { value: 'gke_cluster',          label: 'GCP GKE Cluster',            cloud: 'gcp' },
  // Kubernetes
  { value: 'k8s_workload',         label: 'K8s Workload',               cloud: 'kubernetes' },
  { value: 'k8s_namespace',        label: 'K8s Namespace',              cloud: 'kubernetes' },
  { value: 'k8s_pod',              label: 'K8s Pod',                    cloud: 'kubernetes' },
  // Generic (always shown)
  { value: 'volume',               label: 'Disk / Volume',              cloud: 'generic' },
  { value: 'snapshot',             label: 'Snapshot',                   cloud: 'generic' },
  { value: 'other',                label: 'Other',                      cloud: 'generic' },
];

function AddResourceForm({
  onAdd,
  onCancel,
}: {
  onAdd: (body: AssignmentCreate) => Promise<void>;
  onCancel: () => void;
}) {
  const [accounts,     setAccounts]     = useState<CloudAccount[]>([]);
  const [accountId,    setAccountId]    = useState('');
  const [resourceType, setResourceType] = useState('other');
  const [resourceId,   setResourceId]   = useState('');
  const [resourceName, setResourceName] = useState('');
  const [costUsd,      setCostUsd]      = useState('');
  const [saving,       setSaving]       = useState(false);

  useEffect(() => {
    listPersonalCloudAccounts()
      .then(accts => {
        const active = accts.filter(a => a.status === 'active');
        setAccounts(active);
        if (active.length === 1) {
          setAccountId(active[0].id);
          const first = RESOURCE_TYPES.find(t => t.cloud === active[0].cloud_type || t.cloud === 'generic');
          setResourceType(first?.value ?? 'other');
        }
      })
      .catch(() => {});
  }, []);

  const selectedCloud = accounts.find(a => a.id === accountId)?.cloud_type ?? '';
  const filteredTypes = selectedCloud
    ? RESOURCE_TYPES.filter(t => t.cloud === selectedCloud || t.cloud === 'generic')
    : RESOURCE_TYPES;

  const handleAccountChange = (id: string) => {
    setAccountId(id);
    const acct = accounts.find(a => a.id === id);
    const cloud = acct?.cloud_type ?? '';
    const available = cloud
      ? RESOURCE_TYPES.filter(t => t.cloud === cloud || t.cloud === 'generic')
      : RESOURCE_TYPES;
    setResourceType(available[0]?.value ?? 'other');
  };

  const valid = accountId && resourceId.trim();

  const handleSubmit = async () => {
    if (!valid) return;
    setSaving(true);
    try {
      await onAdd({
        cloud_account_id: accountId,
        resource_type:    resourceType,
        resource_id:      resourceId.trim(),
        resource_name:    resourceName.trim() || undefined,
        cost_usd:         costUsd ? parseFloat(costUsd) : undefined,
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="border border-dashed border-indigo-200 rounded-lg p-3 bg-indigo-50/40 space-y-2 mb-3">
      {/* Account */}
      <div>
        <label className="block text-xs font-medium text-gray-500 mb-1">Cloud account</label>
        {accounts.length > 0 ? (
          <select value={accountId} onChange={e => handleAccountChange(e.target.value)}
            className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-400">
            <option value="">— select account —</option>
            {accounts.map(a => (
              <option key={a.id} value={a.id}>
                {a.alias} ({a.cloud_type.toUpperCase()})
              </option>
            ))}
          </select>
        ) : (
          <p className="text-xs text-gray-400 italic">No active accounts. Connect one in Settings first.</p>
        )}
      </div>

      {/* Resource type + ID on the same row */}
      <div className="flex gap-2">
        <div className="flex-1">
          <label className="block text-xs font-medium text-gray-500 mb-1">Resource type</label>
          <select value={resourceType} onChange={e => setResourceType(e.target.value)}
            className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-400">
            {filteredTypes.map(t => (
              <option key={t.value} value={t.value}>{t.label}</option>
            ))}
          </select>
        </div>
        <div className="flex-1">
          <label className="block text-xs font-medium text-gray-500 mb-1">Resource ID / name</label>
          <input value={resourceId} onChange={e => setResourceId(e.target.value)}
            placeholder="e.g. my-key-vault"
            className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        </div>
      </div>

      {/* Friendly name + cost */}
      <div className="flex gap-2">
        <input value={resourceName} onChange={e => setResourceName(e.target.value)}
          placeholder="Friendly name (optional)"
          className="flex-1 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
        <input type="number" value={costUsd} onChange={e => setCostUsd(e.target.value)}
          placeholder="Monthly cost USD (optional)" min={0} step="0.01"
          className="w-40 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
      </div>

      <div className="flex gap-2 justify-end">
        <button onClick={onCancel}
          className="text-xs px-2 py-1 text-gray-500 hover:bg-gray-100 rounded transition-colors">
          Cancel
        </button>
        <button onClick={handleSubmit} disabled={!valid || saving}
          className="text-xs px-2 py-1 bg-indigo-600 text-white rounded hover:bg-indigo-700 disabled:opacity-40 transition-colors">
          {saving ? 'Adding…' : 'Add resource'}
        </button>
      </div>
    </div>
  );
}

// ── Pool detail panel ─────────────────────────────────────────────────────────

interface PoolDetailProps {
  pool: Pool;
  allPools: Pool[];
  onRefresh: () => void;
}

function PoolDetail({ pool, allPools, onRefresh }: PoolDetailProps) {
  const [rules,         setRules]         = useState<PoolRule[]>([]);
  const [assignments,   setAssignments]   = useState<PoolAssignment[]>([]);
  const [addingRule,    setAddingRule]     = useState(false);
  const [editing,       setEditing]       = useState(false);
  const [addingResource, setAddingResource] = useState(false);
  const [syncing,       setSyncing]       = useState(false);
  const [syncResult,    setSyncResult]    = useState<SyncResult | null>(null);
  const [unitMetrics,   setUnitMetrics]   = useState<UnitMetric[]>([]);
  const [unitEcon,      setUnitEcon]      = useState<UnitEconomicsEntry[]>([]);
  const [addingMetric,  setAddingMetric]  = useState(false);
  const [metricName,    setMetricName]    = useState('');
  const [metricValue,   setMetricValue]   = useState('');
  const [metricPeriod,  setMetricPeriod]  = useState(() => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
  });

  const loadDetail = useCallback(async () => {
    const [r, a, um, ue] = await Promise.all([
      listRules(pool.id),
      listAssignments(pool.id),
      listUnitMetrics(pool.id),
      getUnitEconomics(pool.id),
    ]);
    setRules(r);
    setAssignments(a);
    setUnitMetrics(um);
    setUnitEcon(ue);
  }, [pool.id]);

  useEffect(() => { loadDetail(); }, [loadDetail]);

  const handleAddRule = async (body: RuleCreate) => {
    await createRule(pool.id, body);
    setAddingRule(false);
    loadDetail();
  };

  const handleDeleteRule = async (ruleId: string) => {
    await deleteRule(pool.id, ruleId);
    loadDetail();
  };

  const handleRemoveAssignment = async (assignmentId: string) => {
    await removeAssignment(pool.id, assignmentId);
    loadDetail();
  };

  const handleAddResource = async (body: AssignmentCreate) => {
    await assignResource(pool.id, body);
    setAddingResource(false);
    loadDetail();
  };

  const handleSync = async () => {
    if (rules.length === 0) return;
    setSyncing(true);
    setSyncResult(null);
    try {
      const result = await syncPoolResources(pool.id);
      setSyncResult(result);
      loadDetail();
    } finally {
      setSyncing(false);
    }
  };

  const handleAddMetric = async () => {
    if (!metricName.trim() || !metricValue || !metricPeriod) return;
    await upsertUnitMetric(pool.id, {
      name: metricName.trim(),
      value: parseFloat(metricValue),
      period_month: metricPeriod,
    });
    setMetricName(''); setMetricValue(''); setAddingMetric(false);
    loadDetail();
  };

  const handleDeleteMetric = async (metricId: string) => {
    await deleteUnitMetric(pool.id, metricId);
    loadDetail();
  };

  const handleUpdatePool = async (data: Parameters<typeof PoolForm>[0]['onSave'] extends (d: infer D) => void ? D : never) => {
    await updatePool(pool.id, data);
    setEditing(false);
    onRefresh();
  };

  const totalCost = assignments.reduce((s, a) => s + (a.cost_usd ?? 0), 0);

  // Compute local violations for display (mirrors backend logic)
  const daysElapsed = new Date().getDate();
  const dailyAvg    = daysElapsed > 0 ? totalCost / daysElapsed : 0;
  const localViolations: { type: string; message: string }[] = [];
  if (pool.daily_budget_usd && dailyAvg > pool.daily_budget_usd)
    localViolations.push({ type: 'daily', message: `Avg daily ${fmt(dailyAvg)} exceeds daily limit ${fmt(pool.daily_budget_usd)}` });
  if (pool.total_budget_usd && totalCost > pool.total_budget_usd)
    localViolations.push({ type: 'total', message: `Total ${fmt(totalCost)} exceeds cap ${fmt(pool.total_budget_usd)}` });

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex items-start justify-between">
        <div className="flex items-center gap-3">
          <div className="w-3 h-3 rounded-full flex-shrink-0" style={{ backgroundColor: pool.color ?? '#6366f1' }} />
          <div>
            <h3 className="text-lg font-semibold text-gray-900">{pool.name}</h3>
            {pool.description && <p className="text-sm text-gray-500">{pool.description}</p>}
          </div>
        </div>
        <button onClick={() => setEditing(e => !e)}
          className="p-1.5 text-gray-400 hover:text-indigo-600 hover:bg-indigo-50 rounded-lg transition-colors">
          <Edit2 className="w-4 h-4" />
        </button>
      </div>

      {editing && (
        <PoolForm
          pools={allPools.filter(p => p.id !== pool.id)}
          initial={pool}
          onSave={handleUpdatePool}
          onCancel={() => setEditing(false)}
        />
      )}

      {/* Constraint violations */}
      {localViolations.map((v, i) => (
        <div key={i} className="flex items-start gap-2 p-3 bg-red-50 border border-red-200 rounded-lg text-sm text-red-700">
          <AlertTriangle className="w-4 h-4 flex-shrink-0 mt-0.5" />
          <span>{v.message}</span>
        </div>
      ))}

      {/* Cost summary */}
      <div className="bg-gray-50 rounded-xl p-4">
        <div className="flex items-center justify-between">
          <div>
            <p className="text-xs text-gray-500">Total attributed cost</p>
            <p className="text-2xl font-bold text-gray-900 mt-0.5">{fmt(totalCost)}</p>
          </div>
          <div className="text-right space-y-1">
            {pool.monthly_budget_usd && (
              <p className="text-xs text-gray-500">Monthly: <span className="font-semibold text-gray-700">{fmt(pool.monthly_budget_usd)}/mo</span></p>
            )}
            {pool.daily_budget_usd && (
              <p className="text-xs text-gray-500">Daily limit: <span className="font-semibold text-gray-700">{fmt(pool.daily_budget_usd)}/day</span></p>
            )}
            {pool.total_budget_usd && (
              <p className="text-xs text-gray-500">Total cap: <span className="font-semibold text-gray-700">{fmt(pool.total_budget_usd)}</span></p>
            )}
          </div>
        </div>
        {pool.monthly_budget_usd && pool.monthly_budget_usd > 0 && (
          <BudgetBar pct={totalCost / pool.monthly_budget_usd * 100} />
        )}
      </div>

      {/* Assignment rules */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <h4 className="text-sm font-semibold text-gray-700">Assignment Rules</h4>
          <button onClick={() => setAddingRule(v => !v)}
            className="text-xs text-indigo-600 hover:text-indigo-700 flex items-center gap-1">
            <Plus className="w-3 h-3" /> Add rule
          </button>
        </div>
        {addingRule && (
          <div className="mb-2">
            <AddRuleForm onAdd={handleAddRule} onCancel={() => setAddingRule(false)} />
          </div>
        )}
        {rules.length === 0 && !addingRule ? (
          <p className="text-xs text-gray-400 italic">No rules — resources are assigned manually.</p>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {rules.map(r => (
              <RuleBadge key={r.id} rule={r} onDelete={() => handleDeleteRule(r.id)} />
            ))}
          </div>
        )}
      </div>

      {/* Resources */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <h4 className="text-sm font-semibold text-gray-700">
            Resources <span className="text-gray-400 font-normal">({assignments.length})</span>
          </h4>
          <div className="flex items-center gap-2">
            {rules.length > 0 && (
              <button
                onClick={handleSync}
                disabled={syncing}
                className="flex items-center gap-1 text-xs text-indigo-600 hover:text-indigo-700 disabled:opacity-40"
                title="Scan cloud accounts and auto-assign resources matching this pool's rules"
              >
                <RefreshCw className={`w-3 h-3 ${syncing ? 'animate-spin' : ''}`} />
                {syncing ? 'Syncing…' : 'Sync resources'}
              </button>
            )}
            <button onClick={() => setAddingResource(v => !v)}
              className="text-xs text-indigo-600 hover:text-indigo-700 flex items-center gap-1">
              <Plus className="w-3 h-3" /> Add resource
            </button>
          </div>
        </div>

        {syncResult && (
          <div className={`mb-2 px-3 py-2 rounded-lg text-xs ${
            syncResult.newly_assigned > 0
              ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
              : 'bg-gray-50 text-gray-500 border border-gray-200'
          }`}>
            {syncResult.message
              ? syncResult.message
              : `${syncResult.newly_assigned} new resource${syncResult.newly_assigned !== 1 ? 's' : ''} assigned`
                + ` · ${syncResult.scanned} scanned`}
          </div>
        )}

        {addingResource && (
          <AddResourceForm
            onAdd={handleAddResource}
            onCancel={() => setAddingResource(false)}
          />
        )}

        {assignments.length === 0 && !addingResource ? (
          <p className="text-xs text-gray-400 italic">
            No resources assigned yet. Add a rule then click "Sync resources" to auto-discover,
            or use "Add resource" to assign manually.
          </p>
        ) : (
          <div className="space-y-1 max-h-56 overflow-y-auto pr-1">
            {assignments.map(a => (
              <div key={a.id}
                className="flex items-center justify-between px-3 py-2 bg-white border border-gray-100
                  rounded-lg text-sm hover:border-gray-200 transition-colors group">
                <div className="min-w-0">
                  <p className="font-medium text-gray-800 truncate">
                    {a.resource_name || a.resource_id}
                  </p>
                  <p className="text-xs text-gray-400">
                    {RESOURCE_TYPES.find(t => t.value === a.resource_type)?.label ?? a.resource_type}
                  </p>
                </div>
                <div className="flex items-center gap-3 ml-3 flex-shrink-0">
                  {a.cost_usd != null && (
                    <span className="text-sm font-semibold text-gray-700">{fmt(a.cost_usd)}</span>
                  )}
                  <span className={`text-xs px-1.5 py-0.5 rounded-full ${
                    a.assigned_by === 'auto'
                      ? 'bg-sky-50 text-sky-600'
                      : 'bg-gray-100 text-gray-500'
                  }`}>{a.assigned_by}</span>
                  <button onClick={() => handleRemoveAssignment(a.id)}
                    className="opacity-0 group-hover:opacity-100 text-gray-400 hover:text-red-500 transition-all">
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Unit economics */}
      <div>
        <div className="flex items-center justify-between mb-2">
          <h4 className="text-sm font-semibold text-gray-700">Unit Economics</h4>
          <button onClick={() => setAddingMetric(v => !v)}
            className="text-xs text-indigo-600 hover:text-indigo-700 flex items-center gap-1">
            <Plus className="w-3 h-3" /> Add metric
          </button>
        </div>

        {addingMetric && (
          <div className="border border-dashed border-indigo-200 rounded-lg p-3 bg-indigo-50/40 space-y-2 mb-3">
            <div className="flex gap-2">
              <input value={metricName} onChange={e => setMetricName(e.target.value)}
                placeholder="Metric name (e.g. active users)"
                className="flex-1 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
              <input type="number" value={metricValue} onChange={e => setMetricValue(e.target.value)}
                placeholder="Value" min={0} step="any"
                className="w-24 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
              <input value={metricPeriod} onChange={e => setMetricPeriod(e.target.value)}
                placeholder="YYYY-MM"
                className="w-24 text-xs px-2 py-1.5 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-400" />
            </div>
            <div className="flex gap-2 justify-end">
              <button onClick={() => setAddingMetric(false)}
                className="text-xs px-2 py-1 text-gray-500 hover:bg-gray-100 rounded">Cancel</button>
              <button onClick={handleAddMetric}
                disabled={!metricName.trim() || !metricValue || !metricPeriod}
                className="text-xs px-2 py-1 bg-indigo-600 text-white rounded hover:bg-indigo-700 disabled:opacity-40">
                Save
              </button>
            </div>
          </div>
        )}

        {unitEcon.length > 0 && (
          <div className="overflow-x-auto mb-3">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-gray-400 border-b border-gray-100">
                  <th className="pb-1 text-left font-medium">Metric</th>
                  <th className="pb-1 text-right font-medium">Period</th>
                  <th className="pb-1 text-right font-medium">Value</th>
                  <th className="pb-1 text-right font-medium">Pool cost</th>
                  <th className="pb-1 text-right font-medium">Cost / unit</th>
                </tr>
              </thead>
              <tbody>
                {unitEcon.map((e, i) => (
                  <tr key={i} className="border-b border-gray-50">
                    <td className="py-1.5 font-medium text-gray-700">{e.name}</td>
                    <td className="py-1.5 text-right text-gray-500">{e.period_month}</td>
                    <td className="py-1.5 text-right text-gray-700">{e.metric_value.toLocaleString()}</td>
                    <td className="py-1.5 text-right text-gray-700">{fmt(e.pool_cost_usd)}</td>
                    <td className="py-1.5 text-right font-semibold text-indigo-700">
                      {e.cost_per_unit_usd.toLocaleString('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2 })}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {unitMetrics.length > 0 && (
          <div className="space-y-1">
            {unitMetrics.map(m => (
              <div key={m.id}
                className="flex items-center justify-between px-3 py-1.5 bg-white border border-gray-100 rounded-lg group">
                <span className="text-xs text-gray-700 font-medium">{m.name}</span>
                <div className="flex items-center gap-3">
                  <span className="text-xs text-gray-400">{m.period_month}</span>
                  <span className="text-xs font-semibold text-gray-700">{m.value.toLocaleString()}</span>
                  <button onClick={() => handleDeleteMetric(m.id)}
                    className="opacity-0 group-hover:opacity-100 text-gray-300 hover:text-red-500 transition-all">
                    <X className="w-3 h-3" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {unitMetrics.length === 0 && !addingMetric && (
          <p className="text-xs text-gray-400 italic">
            No unit metrics yet. Add a metric (e.g. "active users", "API calls") to see cost-per-unit.
          </p>
        )}
      </div>
    </div>
  );
}

// ── Pool tree item ────────────────────────────────────────────────────────────

interface PoolTreeItemProps {
  pool: Pool;
  children: Pool[];
  allPools: Pool[];
  chargebackMap: Record<string, ChargebackEntry>;
  selected: string | null;
  onSelect: (id: string) => void;
  onDelete: (id: string) => void;
  depth: number;
}

function PoolTreeItem({
  pool, children, allPools, chargebackMap, selected, onSelect, onDelete, depth,
}: PoolTreeItemProps) {
  const [expanded, setExpanded] = useState(true);
  const hasChildren = children.length > 0;
  const isSelected = selected === pool.id;
  const chargeback = chargebackMap[pool.id];

  return (
    <div>
      <div
        onClick={() => onSelect(pool.id)}
        className={`flex items-center gap-2 px-3 py-2.5 rounded-lg cursor-pointer transition-all
          group text-sm ${isSelected
            ? 'bg-indigo-50 border border-indigo-200'
            : 'hover:bg-gray-50 border border-transparent'}`}
        style={{ paddingLeft: `${12 + depth * 16}px` }}
      >
        {hasChildren ? (
          <button onClick={e => { e.stopPropagation(); setExpanded(v => !v); }}
            className="text-gray-400 hover:text-gray-600 flex-shrink-0">
            {expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
          </button>
        ) : (
          <span className="w-4 flex-shrink-0" />
        )}
        <div className="w-2.5 h-2.5 rounded-full flex-shrink-0"
          style={{ backgroundColor: pool.color ?? '#6366f1' }} />
        <span className={`flex-1 truncate font-medium ${isSelected ? 'text-indigo-700' : 'text-gray-700'}`}>
          {pool.name}
        </span>
        {chargeback && (
          <span className={`text-xs font-semibold ml-auto ${isSelected ? 'text-indigo-600' : 'text-gray-500'}`}>
            {fmt(chargeback.total_cost_usd)}
          </span>
        )}
        <button
          onClick={e => { e.stopPropagation(); onDelete(pool.id); }}
          className="opacity-0 group-hover:opacity-100 ml-1 text-gray-300 hover:text-red-500 transition-all flex-shrink-0"
        >
          <Trash2 className="w-3.5 h-3.5" />
        </button>
      </div>
      {expanded && hasChildren && (
        <div>
          {children.map(child => (
            <PoolTreeItem
              key={child.id}
              pool={child}
              children={allPools.filter(p => p.parent_id === child.id)}
              allPools={allPools}
              chargebackMap={chargebackMap}
              selected={selected}
              onSelect={onSelect}
              onDelete={onDelete}
              depth={depth + 1}
            />
          ))}
        </div>
      )}
    </div>
  );
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function PoolsPage() {
  const [pools,      setPools]      = useState<Pool[]>([]);
  const [chargeback, setChargeback] = useState<ChargebackEntry[]>([]);
  const [selected,   setSelected]   = useState<string | null>(null);
  const [adding,     setAdding]     = useState(false);
  const [loading,    setLoading]    = useState(true);
  const [error,      setError]      = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [p, cb] = await Promise.all([listPools(), getChargeback()]);
      setPools(p);
      setChargeback(cb);
      if (!selected && p.length > 0) setSelected(p[0].id);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to load pools');
    } finally {
      setLoading(false);
    }
  }, [selected]);

  useEffect(() => { load(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const handleCreate = async (data: Parameters<typeof PoolForm>[0]['onSave'] extends (d: infer D) => void ? D : never) => {
    const p = await createPool(data);
    setAdding(false);
    await load();
    setSelected(p.id);
  };

  const handleDelete = async (poolId: string) => {
    if (!confirm('Delete this pool and all its assignments?')) return;
    await deletePool(poolId);
    if (selected === poolId) setSelected(null);
    load();
  };

  const topLevel = pools.filter(p => !p.parent_id);
  const cbMap    = Object.fromEntries(chargeback.map(c => [c.pool_id, c]));
  const topLevelIds = new Set(topLevel.map(p => p.id));
  const total    = chargeback
    .filter(c => topLevelIds.has(c.pool_id))
    .reduce((s, c) => s + c.total_cost_usd, 0);
  const selectedPool = pools.find(p => p.id === selected) ?? null;

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64 text-gray-400">
        <div className="text-center">
          <div className="w-8 h-8 border-2 border-indigo-400 border-t-transparent rounded-full animate-spin mx-auto mb-3" />
          <p className="text-sm">Loading pools…</p>
        </div>
      </div>
    );
  }

  return (
    <div className="max-w-7xl mx-auto space-y-6">
      {/* Page header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Cost Pools</h1>
          <p className="text-sm text-gray-500 mt-0.5">
            Logical cost centers for chargeback &amp; budget tracking
          </p>
        </div>
        <button
          onClick={() => setAdding(v => !v)}
          className="flex items-center gap-2 px-4 py-2 bg-indigo-600 text-white rounded-xl
            hover:bg-indigo-700 transition-colors text-sm font-medium shadow-sm"
        >
          <Plus className="w-4 h-4" /> New Pool
        </button>
      </div>

      {error && (
        <div className="flex items-center gap-2 p-3 bg-red-50 border border-red-200 rounded-lg text-sm text-red-700">
          <AlertTriangle className="w-4 h-4 flex-shrink-0" />
          {error}
        </div>
      )}

      {/* Summary cards */}
      {chargeback.length > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
          <div className="bg-white rounded-xl border border-gray-200 p-4 shadow-sm">
            <p className="text-xs text-gray-500">Total allocated</p>
            <p className="text-xl font-bold text-gray-900 mt-1">{fmt(total)}</p>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4 shadow-sm">
            <p className="text-xs text-gray-500">Pools</p>
            <p className="text-xl font-bold text-gray-900 mt-1">{pools.length}</p>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4 shadow-sm">
            <p className="text-xs text-gray-500">Resources assigned</p>
            <p className="text-xl font-bold text-gray-900 mt-1">
              {chargeback.reduce((s, c) => s + c.resource_count, 0)}
            </p>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4 shadow-sm">
            <p className="text-xs text-gray-500">Constraint violations</p>
            <p className="text-xl font-bold text-red-600 mt-1">
              {chargeback.filter(c =>
                (c.budget_pct != null && c.budget_pct >= 100) ||
                c.constraint_violations.length > 0
              ).length}
            </p>
          </div>
        </div>
      )}

      {/* Main layout */}
      <div className="grid grid-cols-12 gap-6">
        {/* Left — pool tree */}
        <div className="col-span-12 md:col-span-4">
          <div className="bg-white rounded-xl border border-gray-200 shadow-sm overflow-hidden">
            <div className="px-4 py-3 border-b border-gray-100">
              <div className="flex items-center gap-2">
                <DollarSign className="w-4 h-4 text-gray-400" />
                <span className="text-sm font-semibold text-gray-700">Pool Hierarchy</span>
              </div>
            </div>

            <div className="p-2 min-h-[200px]">
              {adding && (
                <div className="mb-2">
                  <PoolForm
                    pools={pools}
                    onSave={handleCreate}
                    onCancel={() => setAdding(false)}
                  />
                </div>
              )}

              {pools.length === 0 && !adding ? (
                <div className="text-center py-10 text-gray-400">
                  <Layers className="w-8 h-8 mx-auto mb-2 opacity-40" />
                  <p className="text-sm">No pools yet</p>
                  <p className="text-xs mt-1">Create your first cost pool to start tracking budgets</p>
                </div>
              ) : (
                topLevel.map(pool => (
                  <PoolTreeItem
                    key={pool.id}
                    pool={pool}
                    children={pools.filter(p => p.parent_id === pool.id)}
                    allPools={pools}
                    chargebackMap={cbMap}
                    selected={selected}
                    onSelect={setSelected}
                    onDelete={handleDelete}
                    depth={0}
                  />
                ))
              )}
            </div>
          </div>

          {/* Chargeback mini-chart */}
          {chargeback.length > 0 && (
            <div className="mt-4 bg-white rounded-xl border border-gray-200 shadow-sm p-4">
              <h3 className="text-sm font-semibold text-gray-700 mb-3">Cost distribution</h3>
              <div className="space-y-2">
                {chargeback
                  .filter(c => c.total_cost_usd > 0)
                  .sort((a, b) => b.total_cost_usd - a.total_cost_usd)
                  .map(c => {
                    const pct = total > 0 ? (c.total_cost_usd / total) * 100 : 0;
                    return (
                      <div key={c.pool_id}>
                        <div className="flex justify-between text-xs mb-0.5">
                          <span className="text-gray-600 truncate max-w-[120px]">{c.name}</span>
                          <span className="text-gray-500 font-medium">
                            {fmt(c.total_cost_usd)}
                            <span className="text-gray-400 ml-1">· {pct.toFixed(0)}%</span>
                          </span>
                        </div>
                        <div className="h-1.5 bg-gray-100 rounded-full overflow-hidden">
                          <div
                            className="h-full rounded-full"
                            style={{
                              width: `${pct}%`,
                              backgroundColor: pools.find(p => p.id === c.pool_id)?.color ?? '#6366f1',
                            }}
                          />
                        </div>
                      </div>
                    );
                  })}
              </div>
            </div>
          )}
        </div>

        {/* Right — pool detail */}
        <div className="col-span-12 md:col-span-8">
          <div className="bg-white rounded-xl border border-gray-200 shadow-sm p-6 min-h-[400px]">
            {selectedPool ? (
              <PoolDetail
                key={selectedPool.id}
                pool={selectedPool}
                allPools={pools}
                onRefresh={load}
              />
            ) : (
              <div className="flex flex-col items-center justify-center h-64 text-gray-400">
                <Layers className="w-10 h-10 mb-3 opacity-30" />
                <p className="text-sm">Select a pool to view details</p>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
