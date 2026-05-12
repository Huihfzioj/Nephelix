import React, { useState, useCallback, useEffect } from 'react';
import {
  Cloud, DollarSign, TrendingUp, TrendingDown, Minus,
  RefreshCw, AlertTriangle, CheckCircle, Info, ChevronDown, ChevronUp,
  Target, ArrowUpRight, ArrowDownRight, Clock, Bell, BellOff,
  Trash2, Plus, Play, Tag,
} from 'lucide-react';
import * as settingsApi  from '../api/settingsApi';
import * as finopsApi    from '../api/finopsApi';
import * as schedulesApi from '../api/schedulesApi';
import * as alertsApi    from '../api/alertsApi';
import type { CloudAccount } from '../types/settings';

// ── helpers ───────────────────────────────────────────────────────────────────

const fmt = (n: number) =>
  n >= 1000 ? `$${(n / 1000).toFixed(1)}k` : `$${n.toFixed(2)}`;

const CLOUD_COLORS: Record<string, string> = {
  aws:   'bg-warning-100 text-warning-800 border-warning-200',
  azure: 'bg-primary-100 text-primary-800 border-primary-200',
  gcp:   'bg-success-100 text-success-800 border-success-200',
};
const CLOUD_LABEL: Record<string, string> = { aws: 'AWS', azure: 'Azure', gcp: 'GCP' };
const DAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

const REC_ICONS: Record<string, React.ReactNode> = {
  budget_alert:         <AlertTriangle className="w-4 h-4 text-danger-500" />,
  cost_spike:           <AlertTriangle className="w-4 h-4 text-danger-400" />,
  idle_service:         <Info          className="w-4 h-4 text-warning-500" />,
  hybrid_benefit:       <Tag           className="w-4 h-4 text-primary-500" />,
  top_spender:          <DollarSign    className="w-4 h-4 text-primary-500" />,
  reserved_hint:        <CheckCircle   className="w-4 h-4 text-success-500" />,
  data_transfer:        <TrendingUp    className="w-4 h-4 text-warning-500" />,
  region_concentration: <Info          className="w-4 h-4 text-gray-400"   />,
};

const CONFIDENCE_BADGE: Record<string, string> = {
  high:   'bg-success-100 text-success-700',
  medium: 'bg-warning-100 text-warning-700',
  low:    'bg-gray-100 text-gray-600',
};

const ORPHAN_ICONS: Record<string, string> = {
  volume:               '💾',
  ip:                   '🌐',
  stopped_instance:     '⏸️',
  idle_instance:        '😴',
  snapshot:             '📸',
  abandoned_lb:         '⚖️',
  image:                '🖼️',
  short_lived_instance: '⚡',
};

const ORPHAN_TYPE_LABEL: Record<string, string> = {
  volume:               'Unattached volumes',
  ip:                   'Unassociated IPs',
  stopped_instance:     'Stopped instances',
  idle_instance:        'Idle instances',
  snapshot:             'Obsolete snapshots',
  abandoned_lb:         'Abandoned load balancers',
  image:                'Obsolete images / AMIs',
  short_lived_instance: 'Short-lived instances',
};

const PIE_COLORS = [
  '#3b82f6','#10b981','#f59e0b','#ef4444','#8b5cf6',
  '#06b6d4','#ec4899','#84cc16','#f97316','#6366f1',
];

// ── Pie chart ─────────────────────────────────────────────────────────────────

function describeArc(cx: number, cy: number, r: number, s: number, e: number) {
  const rad = (d: number) => (d - 90) * (Math.PI / 180);
  const x1 = cx + r * Math.cos(rad(s)); const y1 = cy + r * Math.sin(rad(s));
  const x2 = cx + r * Math.cos(rad(e)); const y2 = cy + r * Math.sin(rad(e));
  return `M ${cx} ${cy} L ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${e-s>180?1:0} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} Z`;
}

const ServicePieChart: React.FC<{ services: finopsApi.ServiceCost[] }> = ({ services }) => {
  const top  = services.slice(0, 9);
  const rest = services.slice(9);
  const items = rest.length > 0
    ? [...top, { service:'Other', cost_usd: rest.reduce((s,x)=>s+x.cost_usd,0), percentage: rest.reduce((s,x)=>s+x.percentage,0) }]
    : top;
  let angle = 0;
  return (
    <div className="flex flex-col sm:flex-row items-center gap-6">
      <svg viewBox="0 0 180 180" className="w-44 h-44 flex-shrink-0">
        {items.map((svc, i) => {
          const slice = Math.min((svc.percentage/100)*360, 359.99);
          if (slice <= 0) return null;
          const path = describeArc(90,90,82,angle,angle+slice);
          angle += (svc.percentage/100)*360;
          return <path key={svc.service} d={path} fill={PIE_COLORS[i%PIE_COLORS.length]} stroke="#fff" strokeWidth="1"/>;
        })}
      </svg>
      <div className="flex flex-col gap-2 flex-1 min-w-0">
        {items.map((svc, i) => (
          <div key={svc.service} className="flex items-center gap-2 text-xs">
            <span className="w-2.5 h-2.5 rounded-sm flex-shrink-0" style={{backgroundColor:PIE_COLORS[i%PIE_COLORS.length]}}/>
            <span className="truncate text-gray-600 flex-1">{svc.service}</span>
            <span className="font-medium text-gray-800">{fmt(svc.cost_usd)}</span>
            <span className="text-gray-400 w-8 text-right">{svc.percentage.toFixed(0)}%</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// ── Service cost trend chart ──────────────────────────────────────────────────

const SVC_LINE_COLORS = ['#3b82f6','#10b981','#f59e0b','#ef4444','#8b5cf6'];

const ServiceTrendChart: React.FC<{
  dailyByService: Record<string, finopsApi.DailyCost[]>;
  byService:      finopsApi.ServiceCost[];
}> = ({ dailyByService, byService }) => {
  const topServices = byService
    .filter(s => (dailyByService[s.service]?.length ?? 0) > 1)
    .slice(0, 5);
  if (topServices.length === 0) return null;

  const allDates = [...new Set(
    Object.values(dailyByService).flat().map(d => d.date)
  )].sort();
  if (allDates.length < 2) return null;

  const W = 500; const H = 120;
  const PL = 48; const PB = 20; const PT = 8; const PR = 16;
  const plotW = W - PL - PR; const plotH = H - PT - PB;

  const costMap: Record<string, Record<string, number>> = {};
  for (const s of topServices) {
    costMap[s.service] = {};
    for (const d of (dailyByService[s.service] ?? [])) costMap[s.service][d.date] = d.cost_usd;
  }
  const maxCost = Math.max(
    ...topServices.flatMap(s => allDates.map(d => costMap[s.service][d] ?? 0)), 0.01
  );
  const xOf = (i: number) => PL + (i / (allDates.length - 1)) * plotW;
  const yOf = (v: number) => PT + plotH - (v / maxCost) * plotH;
  const yLabels = [0, 0.5, 1].map(f => ({ v: maxCost * f, y: yOf(maxCost * f) }));

  return (
    <div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full" style={{ height: 130 }}>
        {yLabels.map(({ v, y }, li) => (
          <g key={li}>
            <line x1={PL} y1={y} x2={W - PR} y2={y} stroke="#f3f4f6" strokeWidth="1"/>
            <text x={PL - 4} y={y + 3} textAnchor="end" fontSize="8" fill="#9ca3af">
              {v >= 1000 ? `$${(v / 1000).toFixed(1)}k` : v >= 1 ? `$${v.toFixed(0)}` : v > 0 ? `$${v.toFixed(2)}` : '$0'}
            </text>
          </g>
        ))}
        {topServices.map((svc, si) => {
          const color  = SVC_LINE_COLORS[si % SVC_LINE_COLORS.length];
          const points = allDates.map((d, i) =>
            `${xOf(i).toFixed(1)},${yOf(costMap[svc.service][d] ?? 0).toFixed(1)}`
          ).join(' ');
          return <polyline key={svc.service} points={points} fill="none"
            stroke={color} strokeWidth="1.5" strokeLinejoin="round"/>;
        })}
        {[0, Math.floor(allDates.length / 2), allDates.length - 1].map((i, xi) => (
          <text key={`x-${xi}`} x={xOf(i)} y={H - 4} textAnchor="middle" fontSize="8" fill="#9ca3af">
            {allDates[i]?.slice(5)}
          </text>
        ))}
      </svg>
      <div className="flex flex-wrap gap-x-4 gap-y-1 mt-2">
        {topServices.map((svc, si) => (
          <div key={svc.service} className="flex items-center gap-1.5 text-xs text-gray-600">
            <span className="inline-block w-4 h-0.5 rounded flex-shrink-0"
              style={{ backgroundColor: SVC_LINE_COLORS[si % SVC_LINE_COLORS.length] }}/>
            <span className="truncate max-w-[120px]">{svc.service}</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// ── Trend line with anomaly markers ───────────────────────────────────────────

const TrendLine: React.FC<{ data: finopsApi.DailyCost[]; anomalies: finopsApi.AnomalyDay[] }> = ({ data, anomalies }) => {
  if (data.length < 2) return null;
  const anomalyDates = new Set(anomalies.map(a => a.date));
  const W=500; const H=90; const PAD=10;
  const max = Math.max(...data.map(d=>d.cost_usd)) || 1;
  const pts = data.map((d,i) => ({
    x: PAD+(i/(data.length-1))*(W-PAD*2),
    y: H-PAD-((d.cost_usd/max)*(H-PAD*2)), d,
  }));
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-24">
      <polyline points={pts.map(p=>`${p.x},${p.y}`).join(' ')} fill="none" stroke="#3b82f6" strokeWidth="2"/>
      <line x1={PAD} y1={H-PAD} x2={W-PAD} y2={H-PAD} stroke="#e5e7eb" strokeWidth="1"/>
      {pts.filter(p=>anomalyDates.has(p.d.date)).map(p=>(
        <g key={p.d.date}>
          <circle cx={p.x} cy={p.y} r="5" fill="#ef4444" stroke="#fff" strokeWidth="1.5"/>
          <title>{p.d.date}: {fmt(p.d.cost_usd)} (anomaly)</title>
        </g>
      ))}
    </svg>
  );
};

// ── Region bars ───────────────────────────────────────────────────────────────

const RegionBreakdown: React.FC<{ byRegion: Record<string, number> }> = ({ byRegion }) => {
  const entries = Object.entries(byRegion).sort((a,b)=>b[1]-a[1]).slice(0,8);
  if (!entries.length) return <p className="text-sm text-gray-400">No region data.</p>;
  const maxVal = entries[0][1] || 1;
  return (
    <div className="space-y-2">
      {entries.map(([region, cost]) => (
        <div key={region} className="flex items-center gap-3">
          <div className="w-28 text-xs text-gray-500 truncate">{region}</div>
          <div className="flex-1 h-2 bg-gray-100 rounded-full overflow-hidden">
            <div className="h-full rounded-full bg-indigo-400 transition-all" style={{width:`${(cost/maxVal)*100}%`}}/>
          </div>
          <div className="w-16 text-right text-xs font-medium text-gray-700">{fmt(cost)}</div>
        </div>
      ))}
    </div>
  );
};

// ── Tag coverage ──────────────────────────────────────────────────────────────

const TagCoverageCard: React.FC<{ coverage: finopsApi.TagCoverage }> = ({ coverage }) => {
  const pct  = coverage.coverage_pct;
  const good = pct >= 80;
  return (
    <div className="card-base p-4">
      <div className="flex items-center gap-2 mb-2">
        <Tag className="w-4 h-4 text-gray-400"/>
        <p className="text-xs text-gray-400">Tag coverage</p>
      </div>
      <p className={`text-2xl font-bold ${good ? 'text-success-600' : 'text-danger-600'}`}>
        {pct.toFixed(0)}%
      </p>
      <div className="mt-2 h-1.5 bg-gray-100 rounded-full overflow-hidden">
        <div className={`h-full rounded-full ${good ? 'bg-success-500' : 'bg-danger-400'}`}
          style={{width:`${pct}%`}}/>
      </div>
      <p className="text-xs text-gray-400 mt-1">
        {coverage.tagged_resources}/{coverage.total_resources} resources tagged
      </p>
      {coverage.untagged_sample.length > 0 && (
        <p className="text-xs text-danger-500 mt-1 truncate">
          Untagged: {coverage.untagged_sample.slice(0,3).join(', ')}{coverage.untagged_sample.length>3?'…':''}
        </p>
      )}
    </div>
  );
};

// ── Orphaned resources ────────────────────────────────────────────────────────

const OrphanPanel: React.FC<{ orphans: finopsApi.OrphanedResource[] }> = ({ orphans }) => {
  const [openGroups, setOpenGroups] = React.useState<Set<string>>(new Set());

  const totalWaste = orphans.reduce((s, o) => s + o.estimated_monthly_cost_usd, 0);

  // Group by resource_type, ordered by group waste desc
  const groups: { type: string; items: finopsApi.OrphanedResource[]; subtotal: number }[] =
    Object.entries(
      orphans.reduce<Record<string, finopsApi.OrphanedResource[]>>((acc, o) => {
        (acc[o.resource_type] ??= []).push(o);
        return acc;
      }, {})
    )
      .map(([type, items]) => ({
        type,
        items,
        subtotal: items.reduce((s, o) => s + o.estimated_monthly_cost_usd, 0),
      }))
      .sort((a, b) => b.subtotal - a.subtotal);

  const toggleGroup = (type: string) =>
    setOpenGroups(prev => {
      const next = new Set(prev);
      next.has(type) ? next.delete(type) : next.add(type);
      return next;
    });

  if (orphans.length === 0) {
    return (
      <div className="card-base p-5">
        <h3 className="text-sm font-semibold text-gray-700 mb-4">Waste &amp; Orphaned Resources</h3>
        <div className="flex items-center gap-3 py-4 text-sm text-gray-500">
          <CheckCircle className="w-5 h-5 text-green-500 flex-shrink-0" />
          No orphaned or idle resources detected
        </div>
      </div>
    );
  }

  return (
    <div className="card-base overflow-hidden">
      {/* Header */}
      <div className="flex items-center justify-between px-5 py-4 border-b border-gray-100">
        <h3 className="text-sm font-semibold text-gray-700">Waste &amp; Orphaned Resources</h3>
        <div className="flex items-center gap-3">
          <span className="text-xs text-gray-400">{orphans.length} resources</span>
          <span className="text-xs font-semibold text-danger-600 bg-danger-50 px-2 py-0.5 rounded-full">
            {fmt(totalWaste)}/mo wasted
          </span>
        </div>
      </div>

      {/* Groups */}
      <div className="divide-y divide-gray-50">
        {groups.map(({ type, items, subtotal }) => {
          const isOpen = openGroups.has(type);
          const icon   = ORPHAN_ICONS[type] ?? '🔧';
          const label  = ORPHAN_TYPE_LABEL[type] ?? type.replace(/_/g, ' ');
          return (
            <div key={type}>
              {/* Group header row */}
              <button
                onClick={() => toggleGroup(type)}
                className="w-full flex items-center gap-3 px-5 py-3 hover:bg-gray-50 transition-colors text-left"
              >
                <span className="text-base flex-shrink-0">{icon}</span>
                <span className="flex-1 text-sm font-medium text-gray-800">{label}</span>
                <span className="text-xs text-gray-400 mr-2">{items.length}×</span>
                {subtotal > 0 && (
                  <span className="text-xs font-semibold text-danger-600 w-20 text-right flex-shrink-0">
                    {fmt(subtotal)}/mo
                  </span>
                )}
                {isOpen
                  ? <ChevronUp   className="w-3.5 h-3.5 text-gray-400 flex-shrink-0 ml-1" />
                  : <ChevronDown className="w-3.5 h-3.5 text-gray-400 flex-shrink-0 ml-1" />}
              </button>

              {/* Item list */}
              {isOpen && (
                <div className="bg-gray-50 divide-y divide-gray-100">
                  {items.map((o, i) => (
                    <div key={i} className="flex items-start gap-3 px-8 py-2.5">
                      <div className="flex-1 min-w-0">
                        <p className="text-sm font-medium text-gray-800 truncate">{o.name}</p>
                        <p className="text-xs text-gray-400 truncate">{o.reason}</p>
                        <p className="text-xs text-gray-400">{o.region}</p>
                      </div>
                      {o.estimated_monthly_cost_usd > 0 && (
                        <span className="text-xs font-semibold text-danger-500 flex-shrink-0 mt-0.5">
                          {fmt(o.estimated_monthly_cost_usd)}/mo
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
};

// ── Kubernetes summary panel ──────────────────────────────────────────────────

const METRICS_SOURCE_LABEL: Record<string, string> = {
  prometheus:    'Prometheus',
  metrics_server:'Metrics Server',
  requests_only: 'Resource Requests (no live metrics)',
};

const ISSUE_LABEL: Record<string, string> = {
  over_provisioned_cpu: 'Over-provisioned CPU',
  over_provisioned_mem: 'Over-provisioned memory',
  idle:                 'Idle pod',
};

// ── Rightsizing panel ─────────────────────────────────────────────────────────

const RT_TYPE_LABEL: Record<string, string> = {
  ec2: 'EC2', rds: 'RDS', azure_vm: 'Azure VM', gce: 'GCE',
};

const RightsizingPanel: React.FC<{ recs: finopsApi.RightsizingRecommendation[] }> = ({ recs }) => {
  const [expanded, setExpanded] = useState<string | null>(null);
  const totalSavings = recs.reduce((s, r) => s + r.estimated_savings_usd, 0);

  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-gray-700">Instance Rightsizing</h3>
        {recs.length > 0 && (
          <span className="text-xs text-success-600 font-semibold">{fmt(totalSavings)}/mo potential savings</span>
        )}
      </div>

      {recs.length === 0 ? (
        <div className="text-center py-8 text-gray-400">
          <CheckCircle className="w-8 h-8 mx-auto mb-2 text-success-400"/>
          <p className="text-sm font-medium text-gray-500">No rightsizing opportunities detected</p>
          <p className="text-xs mt-1">
            Instances need 14+ days of metrics. CPU must be below 40% to trigger a recommendation.
          </p>
        </div>
      ) : (
        <div className="space-y-2">
          {recs.map((r, i) => (
            <div key={i} className="border border-gray-100 rounded-lg overflow-hidden">
              <button
                className="w-full flex items-center gap-3 px-4 py-3 text-left hover:bg-gray-50 transition-colors"
                onClick={() => setExpanded(expanded === String(i) ? null : String(i))}>
                <span className="text-xs font-bold px-2 py-0.5 rounded bg-gray-100 text-gray-600 flex-shrink-0">
                  {RT_TYPE_LABEL[r.resource_type] ?? r.resource_type}
                </span>
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-gray-800 truncate">{r.name}</p>
                  <p className="text-xs text-gray-400">{r.current_type} → {r.recommended_type}</p>
                </div>
                <span className={`text-xs px-2 py-0.5 rounded font-medium flex-shrink-0 ${CONFIDENCE_BADGE[r.confidence] ?? ''}`}>
                  {r.confidence}
                </span>
                <span className="text-sm font-semibold text-success-600 w-20 text-right flex-shrink-0">
                  save {fmt(r.estimated_savings_usd)}
                </span>
                {expanded === String(i)
                  ? <ChevronUp className="w-4 h-4 text-gray-400 flex-shrink-0"/>
                  : <ChevronDown className="w-4 h-4 text-gray-400 flex-shrink-0"/>}
              </button>
              {expanded === String(i) && (
                <div className="px-4 pb-4 pt-2 bg-gray-50 border-t border-gray-100 space-y-1">
                  <p className="text-xs text-gray-600">{r.reason}</p>
                  <div className="flex flex-wrap gap-4 mt-2 text-xs text-gray-500">
                    <span>CPU avg: <b className="text-gray-700">{r.avg_cpu_pct.toFixed(1)}%</b></span>
                    {r.avg_memory_pct != null && (
                      <span>Mem avg: <b className="text-gray-700">{r.avg_memory_pct.toFixed(1)}%</b></span>
                    )}
                    <span>Region: <b className="text-gray-700">{r.region}</b></span>
                    <span>Current: <b className="text-gray-700">{fmt(r.current_monthly_cost_usd)}/mo</b></span>
                    <span>Recommended: <b className="text-success-700">{fmt(r.estimated_monthly_cost_usd)}/mo</b></span>
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

// ── RI / Savings Plan panel ───────────────────────────────────────────────────

const RISPPanel: React.FC<{ risp: finopsApi.RISPAnalysis | null; cloudType: string }> = ({ risp, cloudType }) => {
  const [tab, setTab] = useState<'coverage' | 'ri' | 'sp' | 'gen' | 'offers' | 'expiry'>('coverage');
  const isAzure = cloudType === 'azure';

  const tabs: { key: typeof tab; label: string }[] = [
    { key: 'coverage', label: isAzure ? 'Reservation Coverage' : 'RI Coverage' },
    { key: 'ri',       label: isAzure ? 'Reservation Savings'  : 'RI Breakeven' },
    { key: 'sp',       label: 'Savings Plans' },
    { key: 'gen',      label: 'Gen Upgrades' },
    { key: 'offers',   label: 'Offer Breakdown' },
    { key: 'expiry',   label: isAzure ? 'Expiring Reservations' : 'Expiring RIs' },
  ];

  if (!risp) {
    return (
      <div className="card-base p-5">
        <h3 className="text-sm font-semibold text-gray-700 mb-4">
          {isAzure ? 'Azure Reservations & Savings Plans' : 'Reserved Instances & Savings Plans'}
        </h3>
        <div className="text-center py-8 text-gray-400">
          <Info className="w-8 h-8 mx-auto mb-2 text-gray-300"/>
          {cloudType === 'aws'
            ? <p className="text-sm text-gray-500">RI/SP data not available — Cost Explorer may need to be enabled in your AWS account.</p>
            : cloudType === 'azure'
            ? <p className="text-sm text-gray-500">Reservation analysis unavailable — ensure the service principal has Compute Reader and Cost Management Reader roles.</p>
            : <p className="text-sm text-gray-500">Reserved Instance & Savings Plan analysis is available for AWS and Azure accounts.</p>
          }
        </div>
      </div>
    );
  }

  return (
    <div className="card-base p-5">
      <h3 className="text-sm font-semibold text-gray-700 mb-4">
        {isAzure ? 'Azure Reservations & Savings Plans' : 'Reserved Instances & Savings Plans'}
      </h3>

      {/* tabs */}
      <div className="flex gap-1 mb-4 bg-gray-100 rounded-lg p-1">
        {tabs.map(t => (
          <button key={t.key}
            className={`flex-1 text-xs py-1.5 rounded-md font-medium transition-colors ${
              tab === t.key ? 'bg-white text-primary-700 shadow-sm' : 'text-gray-500 hover:text-gray-700'
            }`}
            onClick={() => setTab(t.key)}>{t.label}</button>
        ))}
      </div>

      {/* RI Coverage */}
      {tab === 'coverage' && (
        <div>
          {risp.ri_coverage ? (
            <div className="space-y-4">
              <div className="grid grid-cols-3 gap-3">
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">{isAzure ? 'Reservation Coverage' : 'RI Coverage'}</p>
                  <p className="text-xl font-bold text-primary-600">{risp.ri_coverage.coverage_pct.toFixed(1)}%</p>
                </div>
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">On-Demand Hours</p>
                  <p className="text-xl font-bold text-warning-600">{risp.ri_coverage.on_demand_hours.toLocaleString()}</p>
                </div>
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">On-Demand Cost</p>
                  <p className="text-xl font-bold text-danger-600">{fmt(risp.ri_coverage.on_demand_cost_usd)}</p>
                </div>
              </div>
              {risp.ri_underutilized.length > 0 && (
                <div>
                  <p className="text-xs font-medium text-gray-600 mb-2">{isAzure ? 'Underutilized Reservations' : 'Underutilized RIs'}</p>
                  <table className="w-full text-xs">
                    <thead><tr className="text-gray-400 border-b border-gray-100">
                      <th className="text-left pb-1">Instance</th>
                      <th className="text-right pb-1">Region</th>
                      <th className="text-right pb-1">Utilization</th>
                      <th className="text-right pb-1">Waste/mo</th>
                    </tr></thead>
                    <tbody>
                      {risp.ri_underutilized.map((u, i) => (
                        <tr key={i} className="border-b border-gray-50">
                          <td className="py-1.5 font-mono">{u.instance_type}</td>
                          <td className="py-1.5 text-right text-gray-500">{u.region}</td>
                          <td className="py-1.5 text-right">
                            <span className="text-warning-600 font-semibold">{u.utilization_pct.toFixed(0)}%</span>
                          </td>
                          <td className="py-1.5 text-right text-danger-600 font-semibold">{fmt(u.estimated_waste_usd)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          ) : (
            <p className="text-sm text-gray-400">No RI coverage data available.</p>
          )}
        </div>
      )}

      {/* RI Breakeven */}
      {tab === 'ri' && (
        <div>
          {risp.ri_breakeven.length > 0 ? (
            <table className="w-full text-xs">
              <thead><tr className="text-gray-400 border-b border-gray-100">
                <th className="text-left pb-1">Instance</th>
                <th className="text-right pb-1">Region</th>
                <th className="text-right pb-1">Savings</th>
                <th className="text-right pb-1">Breakeven</th>
                <th className="text-right pb-1">Count</th>
              </tr></thead>
              <tbody>
                {risp.ri_breakeven.map((b, i) => (
                  <tr key={i} className="border-b border-gray-50">
                    <td className="py-1.5 font-mono">{b.instance_type}</td>
                    <td className="py-1.5 text-right text-gray-500">{b.region}</td>
                    <td className="py-1.5 text-right text-success-600 font-semibold">{b.savings_pct.toFixed(1)}%</td>
                    <td className="py-1.5 text-right">
                      {b.breakeven_months === 0
                        ? <span className="text-success-600 font-semibold">Immediate</span>
                        : <span className="text-gray-700">{b.breakeven_months.toFixed(1)} mo</span>}
                    </td>
                    <td className="py-1.5 text-right text-gray-600">{b.recommended_count}×</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p className="text-sm text-gray-400">No {isAzure ? 'reservation' : 'RI'} recommendations available.</p>
          )}
          {isAzure && risp.ri_breakeven.length > 0 && (
            <p className="text-xs text-gray-400 mt-2">
              Per-meter analysis based on your current VM inventory. Savings assume 1-year no-upfront Azure Reservation (~32% vs on-demand).
            </p>
          )}
        </div>
      )}

      {/* Savings Plans */}
      {tab === 'sp' && (
        <div>
          {risp.savings_plan_gap ? (
            <div className="space-y-3">
              <div className="grid grid-cols-3 gap-3">
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Current Commitment</p>
                  <p className="text-lg font-bold text-gray-700">
                    ${risp.savings_plan_gap.current_commitment_usd.toFixed(2)}/hr
                  </p>
                </div>
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Recommended</p>
                  <p className="text-lg font-bold text-primary-600">
                    ${risp.savings_plan_gap.recommended_commitment_usd.toFixed(2)}/hr
                  </p>
                </div>
                <div className="bg-gray-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Potential Savings</p>
                  <p className="text-lg font-bold text-success-600">
                    {fmt(risp.savings_plan_gap.potential_savings_usd)}/mo
                  </p>
                </div>
              </div>
              <p className="text-xs text-gray-400 text-center">
                Type: {risp.savings_plan_gap.sp_type} · 1-year, no upfront
              </p>
            </div>
          ) : (
            <p className="text-sm text-gray-400">No Savings Plan data available.</p>
          )}
        </div>
      )}

      {/* Generation Upgrades */}
      {tab === 'gen' && (
        <div>
          {risp.generation_upgrades.length > 0 ? (
            <div className="space-y-2">
              {risp.generation_upgrades.map((g, i) => (
                <div key={i} className="border border-gray-100 rounded-lg p-3">
                  <div className="flex items-center justify-between mb-1">
                    <span className="text-sm font-mono font-medium text-gray-800">
                      {g.current_type} → {g.recommended_type}
                    </span>
                    <span className="text-sm font-semibold text-success-600">
                      save {fmt(g.estimated_savings_usd)}/mo
                    </span>
                  </div>
                  <p className="text-xs text-gray-500">{g.reason}</p>
                  <div className="flex gap-4 mt-1.5 text-xs text-gray-400">
                    <span>{g.instance_count} instance{g.instance_count !== 1 ? 's' : ''}</span>
                    <span>Current: {fmt(g.current_monthly_usd)}/mo</span>
                    <span>After: {fmt(g.recommended_monthly_usd)}/mo</span>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-sm text-gray-400">No generation upgrade opportunities detected.</p>
          )}
        </div>
      )}

      {/* Offer Breakdowns */}
      {tab === 'offers' && (
        <div className="space-y-4">
          {(risp.offer_breakdowns ?? []).length > 0 ? (
            risp.offer_breakdowns.map((ob, i) => (
              <div key={i} className="border border-gray-100 rounded-lg overflow-hidden">
                <div className="bg-gray-50 px-3 py-2 flex items-center justify-between">
                  <span className="text-sm font-mono font-medium text-gray-800">{ob.instance_type}</span>
                  <span className="text-xs text-gray-500">
                    {ob.region} · {ob.recommended_count}× · on-demand {fmt(ob.on_demand_monthly_usd)}/mo
                  </span>
                </div>
                <table className="w-full text-xs">
                  <thead>
                    <tr className="text-gray-400 border-b border-gray-100 bg-white">
                      <th className="text-left px-3 py-1.5">Payment</th>
                      <th className="text-center px-3 py-1.5">Term</th>
                      <th className="text-right px-3 py-1.5">Monthly</th>
                      <th className="text-right px-3 py-1.5">Upfront</th>
                      <th className="text-right px-3 py-1.5">Eff. $/hr</th>
                      <th className="text-right px-3 py-1.5">Savings</th>
                      <th className="text-right px-3 py-1.5">Breakeven</th>
                    </tr>
                  </thead>
                  <tbody>
                    {ob.options.map((opt, j) => {
                      const label: Record<string, string> = {
                        NO_UPFRONT: 'No upfront', PARTIAL_UPFRONT: 'Partial upfront', ALL_UPFRONT: 'All upfront',
                      };
                      return (
                        <tr key={j} className="border-b border-gray-50 hover:bg-gray-50">
                          <td className="px-3 py-1.5 text-gray-600">{label[opt.payment_option] ?? opt.payment_option}</td>
                          <td className="px-3 py-1.5 text-center text-gray-500">{opt.term_years}yr</td>
                          <td className="px-3 py-1.5 text-right text-gray-700">{fmt(opt.monthly_cost_usd)}</td>
                          <td className="px-3 py-1.5 text-right text-gray-500">{opt.upfront_cost_usd > 0 ? fmt(opt.upfront_cost_usd) : '—'}</td>
                          <td className="px-3 py-1.5 text-right font-mono text-gray-600">${opt.effective_hourly_usd.toFixed(4)}</td>
                          <td className="px-3 py-1.5 text-right font-semibold text-success-600">{opt.savings_pct.toFixed(1)}%</td>
                          <td className="px-3 py-1.5 text-right text-gray-500">
                            {opt.breakeven_months === 0 ? 'Immediate' : `${opt.breakeven_months.toFixed(1)} mo`}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ))
          ) : (
            <p className="text-sm text-gray-400">No offer breakdown data available. Requires RI recommendations to be present.</p>
          )}
        </div>
      )}

      {/* Expiring RIs */}
      {tab === 'expiry' && (
        <div>
          {(risp.expiring_ris ?? []).length > 0 ? (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-gray-400 border-b border-gray-100">
                  <th className="text-left pb-1.5">Instance</th>
                  <th className="text-right pb-1.5">Region</th>
                  <th className="text-right pb-1.5">Count</th>
                  <th className="text-right pb-1.5">Expires</th>
                  <th className="text-right pb-1.5">Days left</th>
                  <th className="text-right pb-1.5">Monthly cost</th>
                </tr>
              </thead>
              <tbody>
                {risp.expiring_ris.map((ri, i) => {
                  const urgent = ri.days_remaining <= 30;
                  return (
                    <tr key={i} className="border-b border-gray-50">
                      <td className="py-1.5 font-mono">{ri.instance_type}</td>
                      <td className="py-1.5 text-right text-gray-500">{ri.region}</td>
                      <td className="py-1.5 text-right text-gray-600">{ri.instance_count}×</td>
                      <td className="py-1.5 text-right text-gray-500">{ri.end_date}</td>
                      <td className={`py-1.5 text-right font-semibold ${urgent ? 'text-danger-600' : 'text-warning-600'}`}>
                        {ri.days_remaining}d
                      </td>
                      <td className="py-1.5 text-right text-gray-700">{fmt(ri.monthly_cost_usd)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : (
            <p className="text-sm text-gray-400">No reserved instances expiring within the next 90 days.</p>
          )}
        </div>
      )}
    </div>
  );
};

// ── Governance panel ──────────────────────────────────────────────────────────

const SEV_STYLE: Record<string, string> = {
  high:   'bg-red-50 text-red-700 border-red-200',
  medium: 'bg-amber-50 text-amber-700 border-amber-200',
  low:    'bg-gray-50 text-gray-600 border-gray-200',
};

// ── TagAttributionPanel ───────────────────────────────────────────────────────

const TagAttributionPanel: React.FC<{ accountId: string; orgId: string | null }> = ({ accountId, orgId }) => {
  const [tagKey,    setTagKey]    = useState('Environment');
  const [breakdown, setBreakdown] = useState<finopsApi.TagCostBreakdown | null>(null);
  const [loading,   setLoading]   = useState(false);
  const [open,      setOpen]      = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const data = orgId
        ? await finopsApi.getOrgTagAttribution(orgId, accountId, tagKey)
        : await finopsApi.getTagAttribution(accountId, tagKey);
      setBreakdown(data);
    } catch { /* ignore */ } finally { setLoading(false); }
  };

  return (
    <div className="card-base overflow-hidden">
      <button className="w-full flex items-center gap-3 px-5 py-4 hover:bg-gray-50 transition-colors"
        onClick={() => setOpen(!open)}>
        <Tag className="w-4 h-4 text-gray-400"/>
        <span className="text-sm font-semibold text-gray-700 flex-1 text-left">Tag-based cost attribution</span>
        {open ? <ChevronUp className="w-4 h-4 text-gray-400"/> : <ChevronDown className="w-4 h-4 text-gray-400"/>}
      </button>

      {open && (
        <div className="px-5 pb-5 border-t border-gray-100">
          <p className="text-xs text-gray-400 mt-3 mb-3">Group costs by a tag key to see which teams/environments/apps are spending the most.</p>
          <div className="flex gap-2 mb-4">
            <input
              value={tagKey} onChange={e => setTagKey(e.target.value)}
              placeholder="Tag key (e.g. Environment, Team, Project)"
              className="flex-1 text-sm border border-gray-300 rounded-lg px-3 py-1.5 focus:outline-none focus:ring-1 focus:ring-primary-400"
            />
            <button onClick={load} disabled={loading || !tagKey}
              className="text-sm px-3 py-1.5 bg-primary-600 text-white rounded-lg hover:bg-primary-700 disabled:opacity-50">
              {loading ? '…' : 'Analyze'}
            </button>
          </div>

          {breakdown && (
            <div className="space-y-3">
              <div className="flex items-center justify-between text-xs text-gray-400">
                <span>Total: <strong className="text-gray-700">${breakdown.total_cost_usd.toFixed(2)}</strong></span>
                {breakdown.untagged_cost_usd > 0 && (
                  <span>Untagged: <strong className="text-amber-600">${breakdown.untagged_cost_usd.toFixed(2)}</strong></span>
                )}
              </div>
              {breakdown.entries.map((e, i) => (
                <div key={e.tag_value}>
                  <div className="flex justify-between text-xs mb-1">
                    <span className="font-medium text-gray-700">{e.tag_value}</span>
                    <span className="text-gray-500">${e.cost_usd.toFixed(2)} · {e.percentage.toFixed(1)}%</span>
                  </div>
                  <div className="h-2 bg-gray-100 rounded-full overflow-hidden">
                    <div className="h-full rounded-full" style={{
                      width: `${e.percentage}%`,
                      backgroundColor: PIE_COLORS[i % PIE_COLORS.length],
                    }}/>
                  </div>
                </div>
              ))}
              {breakdown.untagged_cost_usd > 0 && (
                <div>
                  <div className="flex justify-between text-xs mb-1">
                    <span className="text-gray-400 italic">Untagged</span>
                    <span className="text-amber-600">${breakdown.untagged_cost_usd.toFixed(2)}</span>
                  </div>
                  <div className="h-2 bg-amber-100 rounded-full overflow-hidden">
                    <div className="h-full bg-amber-400 rounded-full"
                      style={{width: `${(breakdown.untagged_cost_usd / breakdown.total_cost_usd * 100).toFixed(1)}%`}}/>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
};

const GovernancePanel: React.FC<{ findings: finopsApi.GovernanceFinding[] }> = ({ findings }) => {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const high   = findings.filter(f => f.severity === 'high').length;
  const medium = findings.filter(f => f.severity === 'medium').length;

  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-gray-700">Security &amp; Governance</h3>
        <div className="flex items-center gap-2">
          {high   > 0 && <span className="text-xs px-2 py-0.5 bg-red-100 text-red-700 rounded-full font-medium">{high} High</span>}
          {medium > 0 && <span className="text-xs px-2 py-0.5 bg-amber-100 text-amber-700 rounded-full font-medium">{medium} Medium</span>}
          {findings.length === 0 && <span className="text-xs px-2 py-0.5 bg-green-100 text-green-700 rounded-full font-medium">All clear</span>}
        </div>
      </div>
      {findings.length === 0 ? (
        <div className="flex items-center gap-3 py-4 text-sm text-gray-500">
          <CheckCircle className="w-5 h-5 text-green-500 flex-shrink-0" />
          No governance issues detected
        </div>
      ) : (
        <div className="space-y-2">
          {findings.map((f, i) => {
            const key = `${f.resource_id}-${i}`;
            return (
              <div key={key}
                className={`rounded-lg border p-3 ${SEV_STYLE[f.severity] ?? SEV_STYLE.low}`}>
                <div
                  className="flex items-start justify-between cursor-pointer"
                  onClick={() => setExpanded(e => ({ ...e, [key]: !e[key] }))}
                >
                  <div className="flex items-start gap-2 min-w-0">
                    <AlertTriangle className="w-4 h-4 flex-shrink-0 mt-0.5" />
                    <div className="min-w-0">
                      <p className="text-sm font-medium truncate">{f.resource_name}</p>
                      <p className="text-xs opacity-75 truncate">{f.description}</p>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 flex-shrink-0 ml-3">
                    <span className="text-xs opacity-60">{f.region}</span>
                    {expanded[key]
                      ? <ChevronUp className="w-3.5 h-3.5 opacity-50" />
                      : <ChevronDown className="w-3.5 h-3.5 opacity-50" />}
                  </div>
                </div>
                {expanded[key] && (
                  <div className="mt-2 pt-2 border-t border-current border-opacity-20 text-xs space-y-1 opacity-80">
                    <p><span className="font-medium">Resource:</span> {f.resource_type} — {f.resource_id}</p>
                    <p><span className="font-medium">Recommendation:</span> {f.recommendation}</p>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

// ── Duplicate S3 objects panel ────────────────────────────────────────────────

function fmtBytes(b: number): string {
  if (b >= 1024 ** 3) return `${(b / 1024 ** 3).toFixed(1)} GB`;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB`;
  if (b >= 1024)      return `${(b / 1024).toFixed(1)} KB`;
  return `${b} B`;
}

const DuplicatesPanel: React.FC<{ analysis: finopsApi.DuplicateAnalysis }> = ({ analysis }) => {
  const [expanded, setExpanded] = useState<string | null>(null);

  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-gray-700">Duplicate S3 Objects</h3>
        <span className="text-xs px-2 py-0.5 bg-amber-100 text-amber-700 rounded-full font-medium">
          {analysis.total_duplicate_groups} duplicate {analysis.total_duplicate_groups === 1 ? 'group' : 'groups'}
        </span>
      </div>

      {/* Summary stats */}
      <div className="grid grid-cols-3 gap-3 mb-4">
        <div className="bg-gray-50 rounded-lg p-3 text-center">
          <p className="text-xs text-gray-500">Wasted storage</p>
          <p className="text-base font-bold text-gray-800 mt-0.5">{fmtBytes(analysis.total_wasted_bytes)}</p>
        </div>
        <div className="bg-amber-50 rounded-lg p-3 text-center">
          <p className="text-xs text-gray-500">Est. monthly waste</p>
          <p className="text-base font-bold text-amber-700 mt-0.5">${analysis.estimated_monthly_waste_usd.toFixed(2)}</p>
        </div>
        <div className="bg-gray-50 rounded-lg p-3 text-center">
          <p className="text-xs text-gray-500">Duplicate groups</p>
          <p className="text-base font-bold text-gray-800 mt-0.5">{analysis.total_duplicate_groups}</p>
        </div>
      </div>

      {analysis.top_groups.length === 0 ? (
        <div className="flex items-center gap-2 py-3 text-sm text-gray-500">
          <CheckCircle className="w-4 h-4 text-green-500 flex-shrink-0" />
          No duplicate objects found across your S3 buckets
        </div>
      ) : (
        <div className="space-y-1.5">
          {analysis.top_groups.map(g => (
            <div key={g.etag} className="border border-gray-100 rounded-lg overflow-hidden">
              <button
                onClick={() => setExpanded(e => e === g.etag ? null : g.etag)}
                className="w-full flex items-center justify-between px-3 py-2.5 hover:bg-gray-50
                  transition-colors text-left"
              >
                <div className="flex items-center gap-3 min-w-0">
                  {expanded === g.etag
                    ? <ChevronUp   className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
                    : <ChevronDown className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />}
                  <span className="text-xs font-mono text-gray-500 truncate max-w-[140px]">
                    {g.etag.slice(0, 16)}…
                  </span>
                  <span className="text-xs text-gray-400 flex-shrink-0">
                    {g.object_count} copies · {fmtBytes(g.size_bytes)} each
                  </span>
                </div>
                <div className="flex items-center gap-3 flex-shrink-0 ml-3">
                  <span className="text-xs text-gray-500">{fmtBytes(g.wasted_bytes)} wasted</span>
                  <span className="text-xs font-semibold text-amber-600">
                    ${g.estimated_monthly_waste_usd.toFixed(4)}/mo
                  </span>
                </div>
              </button>

              {expanded === g.etag && (
                <div className="border-t border-gray-100 bg-gray-50 px-3 py-2 space-y-1">
                  {g.objects.map((obj, i) => (
                    <div key={i} className="flex items-center justify-between text-xs text-gray-600">
                      <span className="font-mono truncate max-w-[60%]">
                        <span className="text-indigo-600 font-semibold">{obj.bucket}</span>/{obj.key}
                      </span>
                      <span className="text-gray-400 flex-shrink-0 ml-2">{obj.storage_class}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

// ── Traffic cost panel ────────────────────────────────────────────────────────

const TrafficPanel: React.FC<{ analysis: finopsApi.TrafficAnalysis }> = ({ analysis }) => {
  const [tab, setTab] = useState<'internet' | 'cross'>('internet');
  const internet = analysis.top_flows.filter(f => f.transfer_type === 'egress_internet');
  const cross    = analysis.top_flows.filter(f => f.transfer_type === 'cross_region');
  const shown    = tab === 'internet' ? internet : cross;
  const maxCost  = Math.max(...shown.map(f => f.cost_usd), 0.01);

  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-gray-700">Data Transfer Costs</h3>
        <div className="flex items-center gap-3">
          <span className="text-xs text-gray-500">
            Total egress: <span className="font-semibold text-gray-700">${analysis.total_egress_cost_usd.toFixed(2)}</span>
          </span>
          <span className="text-xs text-gray-500">
            Cross-region: <span className="font-semibold text-gray-700">${analysis.total_cross_region_cost_usd.toFixed(2)}</span>
          </span>
        </div>
      </div>

      {/* Tab switcher */}
      <div className="flex gap-1 mb-4 bg-gray-100 rounded-lg p-0.5 w-fit">
        {([['internet', 'Internet Egress'], ['cross', 'Cross-Region']] as const).map(([k, label]) => (
          <button
            key={k}
            onClick={() => setTab(k)}
            className={`px-3 py-1 text-xs font-medium rounded-md transition-all ${
              tab === k ? 'bg-white text-gray-800 shadow-sm' : 'text-gray-500 hover:text-gray-700'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {shown.length === 0 ? (
        <p className="text-sm text-gray-400 italic py-4 text-center">
          No {tab === 'internet' ? 'internet egress' : 'cross-region'} costs found in the last 30 days
        </p>
      ) : (
        <div className="space-y-2">
          {shown.map((flow, i) => (
            <div key={i} className="space-y-1">
              <div className="flex items-center justify-between text-xs">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="font-medium text-gray-700 truncate">{flow.source_region}</span>
                  <span className="text-gray-400 flex-shrink-0">→</span>
                  <span className="text-gray-600 truncate">{flow.destination}</span>
                </div>
                <div className="flex items-center gap-3 flex-shrink-0 ml-3">
                  <span className="text-gray-400">{flow.usage_gb.toFixed(1)} GB</span>
                  <span className="font-semibold text-gray-800 w-16 text-right">
                    ${flow.cost_usd.toFixed(2)}
                  </span>
                </div>
              </div>
              <div className="h-1.5 bg-gray-100 rounded-full overflow-hidden">
                <div
                  className="h-full rounded-full bg-sky-400"
                  style={{ width: `${(flow.cost_usd / maxCost) * 100}%` }}
                />
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

// ── K8s panel ─────────────────────────────────────────────────────────────────

const K8sPanel: React.FC<{ k8s: finopsApi.K8sSummary }> = ({ k8s }) => {
  const [tab, setTab] = React.useState<'namespaces'|'nodes'|'pods'|'rightsizing'>('namespaces');
  const maxNsCost = Math.max(...k8s.by_namespace.map(n => n.total_cost_usd), 1);

  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h3 className="text-sm font-semibold text-gray-700">
            Kubernetes — {k8s.cluster_name}
          </h3>
          <p className="text-xs text-gray-400 mt-0.5">
            {k8s.node_count} nodes · {k8s.pod_count} pods · {k8s.namespace_count} namespaces ·{' '}
            <span className="text-gray-500">{METRICS_SOURCE_LABEL[k8s.metrics_source] ?? k8s.metrics_source}</span>
          </p>
        </div>
        <div className="text-right">
          <p className="text-xl font-bold text-gray-900">{fmt(k8s.total_cost_usd)}</p>
          <p className="text-xs text-gray-400">{k8s.period_days}-day estimate</p>
        </div>
      </div>

      {/* CPU / Mem cost split */}
      <div className="flex gap-4 mb-4">
        <div className="flex-1 bg-blue-50 rounded-lg p-3">
          <p className="text-xs text-blue-500">CPU cost</p>
          <p className="text-lg font-bold text-blue-700">{fmt(k8s.cpu_cost_usd)}</p>
        </div>
        <div className="flex-1 bg-purple-50 rounded-lg p-3">
          <p className="text-xs text-purple-500">Memory cost</p>
          <p className="text-lg font-bold text-purple-700">{fmt(k8s.mem_cost_usd)}</p>
        </div>
        {k8s.right_sizing.length > 0 && (
          <div className="flex-1 bg-success-50 rounded-lg p-3">
            <p className="text-xs text-success-600">Potential savings</p>
            <p className="text-lg font-bold text-success-700">
              {fmt(k8s.right_sizing.reduce((s, r) => s + r.estimated_savings_usd, 0))}
            </p>
          </div>
        )}
      </div>

      {/* Tab bar */}
      <div className="flex gap-1 border-b border-gray-100 mb-4">
        {(['namespaces','nodes','pods','rightsizing'] as const).map(t => (
          <button key={t} onClick={() => setTab(t)}
            className={`text-xs px-3 py-1.5 rounded-t transition-colors ${
              tab === t
                ? 'bg-primary-50 text-primary-700 border-b-2 border-primary-500 font-medium'
                : 'text-gray-500 hover:text-gray-700'
            }`}>
            {t === 'rightsizing' ? 'Right-sizing' : t.charAt(0).toUpperCase() + t.slice(1)}
            {t === 'rightsizing' && k8s.right_sizing.length > 0 && (
              <span className="ml-1 bg-warning-100 text-warning-700 text-xs px-1 rounded-full">
                {k8s.right_sizing.length}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* Namespaces tab */}
      {tab === 'namespaces' && (
        <div className="space-y-2">
          {k8s.by_namespace.slice(0, 12).map(ns => (
            <div key={ns.namespace} className="flex items-center gap-3">
              <div className="w-32 text-xs text-gray-600 truncate font-mono">{ns.namespace}</div>
              <div className="flex-1 h-2 bg-gray-100 rounded-full overflow-hidden">
                <div className="h-full rounded-full bg-blue-400"
                  style={{ width: `${(ns.total_cost_usd / maxNsCost) * 100}%` }}/>
              </div>
              <div className="text-xs font-medium text-gray-700 w-16 text-right">{fmt(ns.total_cost_usd)}</div>
              <div className="text-xs text-gray-400 w-12 text-right">{ns.pod_count} pods</div>
            </div>
          ))}
        </div>
      )}

      {/* Nodes tab */}
      {tab === 'nodes' && (
        <div className="space-y-2">
          {k8s.by_node.slice(0, 12).map(n => (
            <div key={n.node} className="flex items-center gap-3 py-1 border-b border-gray-50 last:border-0">
              <div className="flex-1 min-w-0">
                <p className="text-xs font-medium text-gray-800 truncate">{n.node}</p>
                <p className="text-xs text-gray-400">
                  {n.instance_type || 'unknown'}{n.region ? ` · ${n.region}` : ''}
                  {' · '}{n.cpu_cores} CPU · {n.mem_gb.toFixed(0)} GB
                </p>
              </div>
              <span className="text-sm font-semibold text-gray-700">{fmt(n.total_cost_usd)}</span>
            </div>
          ))}
        </div>
      )}

      {/* Top pods tab */}
      {tab === 'pods' && (
        <div className="space-y-1">
          <div className="flex text-xs text-gray-400 px-1 mb-1 gap-2">
            <span className="flex-1">Pod / Namespace</span>
            <span className="w-20 text-right">CPU eff.</span>
            <span className="w-20 text-right">Mem eff.</span>
            <span className="w-16 text-right">Cost</span>
          </div>
          {k8s.top_pods.map((p, i) => (
            <div key={i} className="flex items-center gap-2 py-1 border-b border-gray-50 last:border-0 text-xs">
              <div className="flex-1 min-w-0">
                <p className="font-mono text-gray-800 truncate">{p.pod}</p>
                <p className="text-gray-400">{p.namespace}{p.workload_name ? ` · ${p.workload_kind}/${p.workload_name}` : ''}</p>
              </div>
              <span className={`w-20 text-right font-medium ${
                p.cpu_efficiency_pct < 0 ? 'text-gray-400' :
                p.cpu_efficiency_pct < 20 ? 'text-danger-600' :
                p.cpu_efficiency_pct < 60 ? 'text-warning-600' : 'text-success-600'
              }`}>
                {p.cpu_efficiency_pct < 0 ? '—' : `${p.cpu_efficiency_pct.toFixed(0)}%`}
              </span>
              <span className={`w-20 text-right font-medium ${
                p.mem_efficiency_pct < 0 ? 'text-gray-400' :
                p.mem_efficiency_pct < 20 ? 'text-danger-600' :
                p.mem_efficiency_pct < 60 ? 'text-warning-600' : 'text-success-600'
              }`}>
                {p.mem_efficiency_pct < 0 ? '—' : `${p.mem_efficiency_pct.toFixed(0)}%`}
              </span>
              <span className="w-16 text-right font-semibold text-gray-700">{fmt(p.total_cost_usd)}</span>
            </div>
          ))}
        </div>
      )}

      {/* Right-sizing tab */}
      {tab === 'rightsizing' && (
        k8s.right_sizing.length === 0
          ? <p className="text-sm text-gray-400">No right-sizing recommendations — all pods look well-sized.</p>
          : (
            <div className="space-y-2">
              {k8s.right_sizing.map((r, i) => (
                <div key={i} className="border border-gray-100 rounded-lg px-4 py-3">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="text-xs font-semibold text-gray-800 truncate">{r.workload}</p>
                      <p className="text-xs text-gray-400">{r.namespace} · {ISSUE_LABEL[r.issue] ?? r.issue}</p>
                      <p className="text-xs text-gray-500 mt-1">
                        CPU: {r.cpu_requested} → <span className="text-success-600 font-medium">{r.cpu_recommended}</span>
                        {' · '}
                        Mem: {r.mem_requested} → <span className="text-success-600 font-medium">{r.mem_recommended}</span>
                      </p>
                    </div>
                    {r.estimated_savings_usd > 0 && (
                      <span className="text-success-600 font-semibold text-sm flex-shrink-0">
                        save {fmt(r.estimated_savings_usd)}
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )
      )}
    </div>
  );
};

// ── Power schedules panel ─────────────────────────────────────────────────────

const SchedulesPanel: React.FC<{ accountId: string }> = ({ accountId }) => {
  const [schedules, setSchedules] = useState<schedulesApi.Schedule[]>([]);
  const [open, setOpen]           = useState(false);
  const [adding, setAdding]       = useState(false);
  const [form, setForm]           = useState({
    name: '', start_time: '08:00', stop_time: '20:00',
    days_of_week: [0,1,2,3,4] as number[],
    timezone: 'UTC', resource_tag_key: '', resource_tag_val: '',
  });

  useEffect(() => {
    schedulesApi.listSchedules(accountId).then(setSchedules).catch(()=>setSchedules([]));
  }, [accountId]);

  const toggleDay = (d: number) =>
    setForm(f => ({...f, days_of_week: f.days_of_week.includes(d) ? f.days_of_week.filter(x=>x!==d) : [...f.days_of_week,d]}));

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const created = await schedulesApi.createSchedule(accountId, {
        name: form.name,
        start_time: form.start_time || undefined,
        stop_time: form.stop_time || undefined,
        days_of_week: form.days_of_week,
        timezone: form.timezone,
        resource_tag_key: form.resource_tag_key || undefined,
        resource_tag_val: form.resource_tag_val || undefined,
      });
      setSchedules(s=>[...s, created]);
      setAdding(false);
      setForm({name:'',start_time:'08:00',stop_time:'20:00',days_of_week:[0,1,2,3,4],timezone:'UTC',resource_tag_key:'',resource_tag_val:''});
    } catch { /* ignore */ }
  };

  const del = async (id: string) => {
    await schedulesApi.deleteSchedule(id).catch(()=>{});
    setSchedules(s=>s.filter(x=>x.id!==id));
  };

  const toggle = async (sched: schedulesApi.Schedule) => {
    const updated = await schedulesApi.updateSchedule(sched.id, {enabled: !sched.enabled}).catch(()=>null);
    if (updated) setSchedules(s=>s.map(x=>x.id===updated.id?updated:x));
  };

  const execute = async (id: string) => {
    const res = await schedulesApi.executeSchedule(id).catch(e=>({action:`Error: ${e.message}`}));
    alert(res.action);
  };

  return (
    <div className="card-base overflow-hidden">
      <button className="w-full flex items-center gap-3 px-5 py-4 hover:bg-gray-50 transition-colors"
        onClick={()=>setOpen(!open)}>
        <Clock className="w-4 h-4 text-gray-400"/>
        <span className="text-sm font-semibold text-gray-700 flex-1 text-left">
          Power schedules
          {schedules.length > 0 && (
            <span className="ml-2 text-xs bg-gray-100 text-gray-500 px-1.5 py-0.5 rounded-full">
              {schedules.length}
            </span>
          )}
        </span>
        {open ? <ChevronUp className="w-4 h-4 text-gray-400"/> : <ChevronDown className="w-4 h-4 text-gray-400"/>}
      </button>

      {open && (
        <div className="px-5 pb-5 border-t border-gray-100">
          <p className="text-xs text-gray-400 mt-3 mb-4">
            Automatically start and stop cloud instances on a schedule to save on dev/test environments.
          </p>

          {schedules.map(s => (
            <div key={s.id} className="flex items-center gap-3 py-2 border-b border-gray-50">
              <div className="flex-1 min-w-0">
                <p className="text-sm font-medium text-gray-800">{s.name}</p>
                <p className="text-xs text-gray-400">
                  {s.start_time && `Start ${s.start_time}`}
                  {s.start_time && s.stop_time && ' · '}
                  {s.stop_time && `Stop ${s.stop_time}`}
                  {' · '}
                  {(s.days_of_week||[]).map(d=>DAY_LABELS[d]).join(',')}
                </p>
              </div>
              <button onClick={()=>toggle(s)} title={s.enabled?'Disable':'Enable'}
                className={`text-xs px-2 py-0.5 rounded-full ${s.enabled?'bg-success-100 text-success-700':'bg-gray-100 text-gray-400'}`}>
                {s.enabled?'on':'off'}
              </button>
              <button onClick={()=>execute(s.id)} title="Run now"
                className="text-gray-400 hover:text-primary-600 transition-colors">
                <Play className="w-3.5 h-3.5"/>
              </button>
              <button onClick={()=>del(s.id)} className="text-gray-300 hover:text-danger-500 transition-colors">
                <Trash2 className="w-3.5 h-3.5"/>
              </button>
            </div>
          ))}

          {adding ? (
            <form onSubmit={submit} className="mt-4 space-y-3">
              <input required placeholder="Schedule name" value={form.name}
                onChange={e=>setForm(f=>({...f,name:e.target.value}))}
                className="w-full text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
              <div className="flex gap-3">
                <div className="flex-1">
                  <label className="text-xs text-gray-500 block mb-1">Start time</label>
                  <input type="time" value={form.start_time}
                    onChange={e=>setForm(f=>({...f,start_time:e.target.value}))}
                    className="w-full text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
                </div>
                <div className="flex-1">
                  <label className="text-xs text-gray-500 block mb-1">Stop time</label>
                  <input type="time" value={form.stop_time}
                    onChange={e=>setForm(f=>({...f,stop_time:e.target.value}))}
                    className="w-full text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
                </div>
              </div>
              <div>
                <label className="text-xs text-gray-500 block mb-1">Days</label>
                <div className="flex gap-1 flex-wrap">
                  {DAY_LABELS.map((d,i) => (
                    <button type="button" key={d} onClick={()=>toggleDay(i)}
                      className={`text-xs px-2 py-1 rounded ${form.days_of_week.includes(i)?'bg-primary-500 text-white':'bg-gray-100 text-gray-500'}`}>
                      {d}
                    </button>
                  ))}
                </div>
              </div>
              <div className="flex gap-3">
                <input placeholder="Tag key (optional)" value={form.resource_tag_key}
                  onChange={e=>setForm(f=>({...f,resource_tag_key:e.target.value}))}
                  className="flex-1 text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
                <input placeholder="Tag value" value={form.resource_tag_val}
                  onChange={e=>setForm(f=>({...f,resource_tag_val:e.target.value}))}
                  className="flex-1 text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
              </div>
              <div className="flex gap-2">
                <button type="submit" className="button-primary text-sm">Save schedule</button>
                <button type="button" onClick={()=>setAdding(false)} className="text-sm text-gray-400 hover:text-gray-600">Cancel</button>
              </div>
            </form>
          ) : (
            <button onClick={()=>setAdding(true)}
              className="mt-4 flex items-center gap-1.5 text-sm text-primary-600 hover:text-primary-700">
              <Plus className="w-4 h-4"/> Add schedule
            </button>
          )}
        </div>
      )}
    </div>
  );
};

// ── Alert destinations panel ──────────────────────────────────────────────────

const EVENT_LABELS: Record<string, string> = {
  budget_exceeded:  'Budget exceeded',
  anomaly_detected: 'Anomaly detected',
  orphan_found:     'Orphaned resources found',
};

const AlertsPanel: React.FC<{ accountId: string }> = ({ accountId }) => {
  const [dests, setDests]   = useState<alertsApi.AlertDestination[]>([]);
  const [open, setOpen]     = useState(false);
  const [adding, setAdding] = useState(false);
  const [form, setForm]     = useState<{
    type: alertsApi.AlertType;
    destination: string;
    events: alertsApi.AlertEvent[];
  }>({ type: 'email', destination: '', events: ['budget_exceeded', 'anomaly_detected', 'orphan_found'] });

  useEffect(() => {
    alertsApi.listAlerts(accountId).then(setDests).catch(()=>setDests([]));
  }, [accountId]);

  const toggleEvent = (e: alertsApi.AlertEvent) =>
    setForm(f => ({...f, events: f.events.includes(e) ? f.events.filter(x=>x!==e) : [...f.events,e]}));

  const submit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    const created = await alertsApi.createAlert(accountId, form).catch(()=>null);
    if (created) { setDests(d=>[...d,created]); setAdding(false); }
  };

  const toggle = async (dest: alertsApi.AlertDestination) => {
    const updated = await alertsApi.toggleAlert(dest.id).catch(()=>null);
    if (updated) setDests(d=>d.map(x=>x.id===updated.id?updated:x));
  };

  const del = async (id: string) => {
    await alertsApi.deleteAlert(id).catch(()=>{});
    setDests(d=>d.filter(x=>x.id!==id));
  };

  return (
    <div className="card-base overflow-hidden">
      <button className="w-full flex items-center gap-3 px-5 py-4 hover:bg-gray-50 transition-colors"
        onClick={()=>setOpen(!open)}>
        <Bell className="w-4 h-4 text-gray-400"/>
        <span className="text-sm font-semibold text-gray-700 flex-1 text-left">
          Alert destinations
          {dests.length > 0 && (
            <span className="ml-2 text-xs bg-gray-100 text-gray-500 px-1.5 py-0.5 rounded-full">
              {dests.length}
            </span>
          )}
        </span>
        {open ? <ChevronUp className="w-4 h-4 text-gray-400"/> : <ChevronDown className="w-4 h-4 text-gray-400"/>}
      </button>

      {open && (
        <div className="px-5 pb-5 border-t border-gray-100">
          <p className="text-xs text-gray-400 mt-3 mb-4">
            Get notified by email or webhook when your budget is exceeded, anomalies are detected, or orphaned resources are found.
          </p>

          {dests.map(dest => (
            <div key={dest.id} className="flex items-start gap-3 py-2 border-b border-gray-50">
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                  <span className={`text-xs px-1.5 py-0.5 rounded font-mono ${dest.type==='email'?'bg-primary-50 text-primary-700':'bg-purple-50 text-purple-700'}`}>
                    {dest.type}
                  </span>
                  <p className="text-sm text-gray-700 truncate">{dest.destination}</p>
                </div>
                <p className="text-xs text-gray-400 mt-0.5">
                  {dest.events.map(e=>EVENT_LABELS[e]||e).join(' · ')}
                </p>
              </div>
              <button onClick={()=>toggle(dest)} title={dest.enabled?'Mute':'Unmute'}
                className={`${dest.enabled?'text-success-600':'text-gray-300'} hover:opacity-70 transition-opacity`}>
                {dest.enabled ? <Bell className="w-4 h-4"/> : <BellOff className="w-4 h-4"/>}
              </button>
              <button onClick={()=>del(dest.id)} className="text-gray-300 hover:text-danger-500 transition-colors">
                <Trash2 className="w-3.5 h-3.5"/>
              </button>
            </div>
          ))}

          {adding ? (
            <form onSubmit={submit} className="mt-4 space-y-3">
              <div className="flex gap-2">
                {(['email','webhook'] as alertsApi.AlertType[]).map(t => (
                  <button type="button" key={t} onClick={()=>setForm(f=>({...f,type:t}))}
                    className={`text-sm px-3 py-1.5 rounded-lg border ${form.type===t?'border-primary-500 bg-primary-50 text-primary-700':'border-gray-200 text-gray-500'}`}>
                    {t}
                  </button>
                ))}
              </div>
              <input required placeholder={form.type==='email'?'you@example.com':'https://hooks.example.com/...'}
                value={form.destination} onChange={e=>setForm(f=>({...f,destination:e.target.value}))}
                className="w-full text-sm border border-gray-300 rounded-lg px-3 py-2 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
              <div>
                <label className="text-xs text-gray-500 block mb-1">Notify on</label>
                <div className="space-y-1">
                  {(Object.keys(EVENT_LABELS) as alertsApi.AlertEvent[]).map(e => (
                    <label key={e} className="flex items-center gap-2 cursor-pointer">
                      <input type="checkbox" checked={form.events.includes(e)}
                        onChange={()=>toggleEvent(e)} className="rounded text-primary-500"/>
                      <span className="text-sm text-gray-600">{EVENT_LABELS[e]}</span>
                    </label>
                  ))}
                </div>
              </div>
              <div className="flex gap-2">
                <button type="submit" className="button-primary text-sm">Add destination</button>
                <button type="button" onClick={()=>setAdding(false)} className="text-sm text-gray-400 hover:text-gray-600">Cancel</button>
              </div>
            </form>
          ) : (
            <button onClick={()=>setAdding(true)}
              className="mt-4 flex items-center gap-1.5 text-sm text-primary-600 hover:text-primary-700">
              <Plus className="w-4 h-4"/> Add destination
            </button>
          )}
        </div>
      )}
    </div>
  );
};

// ── Comparison + budget helpers ───────────────────────────────────────────────

const ComparisonCard: React.FC<{ comparison: finopsApi.CostComparison }> = ({ comparison }) => {
  const up   = comparison.trend === 'up';
  const Icon = up ? ArrowUpRight : comparison.trend === 'down' ? ArrowDownRight : Minus;
  const col  = up ? 'text-danger-600' : comparison.trend === 'down' ? 'text-success-600' : 'text-gray-500';
  return (
    <div className="card-base p-4">
      <p className="text-xs text-gray-400 mb-1">Period comparison</p>
      <div className="flex items-center gap-1">
        <Icon className={`w-5 h-5 ${col}`}/>
        <p className={`text-xl font-bold ${col}`}>
          {comparison.change_pct > 0 ? '+' : ''}{comparison.change_pct.toFixed(1)}%
        </p>
      </div>
      <p className="text-xs text-gray-400 mt-1">
        {fmt(comparison.previous_period_usd)} → {fmt(comparison.current_period_usd)}
      </p>
    </div>
  );
};

const BudgetBar: React.FC<{ spent: number; budget: number }> = ({ spent, budget }) => {
  const pct  = Math.min((spent / budget) * 100, 100);
  const over = spent > budget;
  return (
    <div className="mt-3">
      <div className="flex justify-between text-xs mb-1">
        <span className="text-gray-500">vs budget</span>
        <span className={over ? 'text-danger-600 font-semibold' : 'text-gray-600'}>
          {fmt(spent)} / {fmt(budget)}
        </span>
      </div>
      <div className="h-2 bg-gray-100 rounded-full overflow-hidden">
        <div className={`h-full rounded-full transition-all ${over?'bg-danger-500':'bg-success-500'}`}
          style={{width:`${pct}%`}}/>
      </div>
    </div>
  );
};

// ── Full report view ──────────────────────────────────────────────────────────

const ReportView: React.FC<{ report: finopsApi.FinOpsReport; accountId: string; orgId: string | null }> = ({ report, accountId, orgId }) => {
  const [expanded, setExpanded] = useState<string | null>(null);
  const { summary, recommendations, forecast, anomaly_days, service_anomalies,
          comparison, budget_usd, orphaned_resources, tag_coverage } = report;

  const TrendIcon = forecast?.trend === 'increasing'
    ? <TrendingUp   className="w-4 h-4 text-danger-500"/>
    : forecast?.trend === 'decreasing'
    ? <TrendingDown className="w-4 h-4 text-success-500"/>
    : <Minus        className="w-4 h-4 text-gray-400"/>;

  const totalSavings = recommendations.reduce((s,r)=>s+r.estimated_savings_usd,0);

  return (
    <div className="space-y-6 animate-fadeIn">
      {/* summary cards */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="card-base p-4">
          <p className="text-xs text-gray-400 mb-1">Total spend</p>
          <p className="text-2xl font-bold text-gray-900">{fmt(summary.total_cost_usd)}</p>
          <p className="text-xs text-gray-400 mt-1">{summary.period_start} → {summary.period_end}</p>
          {budget_usd && <BudgetBar spent={summary.total_cost_usd} budget={budget_usd}/>}
        </div>
        <div className="card-base p-4">
          <p className="text-xs text-gray-400 mb-1">Top service</p>
          <p className="text-sm font-semibold text-gray-900 truncate">
            {summary.by_service[0]?.service ?? '—'}
          </p>
          <p className="text-xl font-bold text-gray-900">{fmt(summary.by_service[0]?.cost_usd ?? 0)}</p>
        </div>
        {comparison && <ComparisonCard comparison={comparison}/>}
        {tag_coverage && <TagCoverageCard coverage={tag_coverage}/>}
        {!tag_coverage && forecast && (
          <div className="card-base p-4">
            <p className="text-xs text-gray-400 mb-1">30-day forecast</p>
            <p className="text-2xl font-bold text-gray-900">{fmt(forecast.predicted_cost_usd)}</p>
            <div className="flex items-center gap-1 mt-1">
              {TrendIcon}
              <span className="text-xs text-gray-500">
                {forecast.trend_pct > 0 ? '+' : ''}{forecast.trend_pct.toFixed(1)}%
              </span>
            </div>
          </div>
        )}
      </div>

      {/* anomaly banner */}
      {anomaly_days.length > 0 && (
        <div className="flex items-start gap-3 bg-danger-50 border border-danger-200 rounded-xl px-4 py-3">
          <AlertTriangle className="w-4 h-4 text-danger-500 mt-0.5 flex-shrink-0"/>
          <div>
            <p className="text-sm font-semibold text-danger-800">
              {anomaly_days.length} anomalous day{anomaly_days.length > 1 ? 's' : ''} detected
            </p>
            <p className="text-xs text-danger-600 mt-0.5">
              {anomaly_days.map(a =>
                `${a.date} (${fmt(a.cost_usd)}, z=${a.z_score > 0 ? '+' : ''}${a.z_score})`
              ).join(' · ')}
            </p>
          </div>
        </div>
      )}

      {/* service anomaly panel */}
      {(service_anomalies ?? []).length > 0 && (
        <div className="card-base p-4">
          <div className="flex items-center gap-2 mb-3">
            <AlertTriangle className="w-4 h-4 text-warning-500"/>
            <h3 className="text-sm font-semibold text-gray-700">Service anomalies</h3>
            <span className="ml-auto text-xs bg-warning-100 text-warning-700 px-2 py-0.5 rounded-full font-medium">
              {service_anomalies.length} service{service_anomalies.length > 1 ? 's' : ''}
            </span>
          </div>
          <div className="space-y-2">
            {service_anomalies.map((a, i) => (
              <div key={i} className="flex items-center gap-3 px-3 py-2 bg-warning-50 rounded-lg border border-warning-100">
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-gray-800 truncate">{a.service}</p>
                  <p className="text-xs text-gray-400">{a.detected_date}</p>
                </div>
                <div className="text-right flex-shrink-0">
                  <p className="text-sm font-semibold text-gray-800">{fmt(a.actual_cost_usd)}</p>
                  <p className="text-xs text-gray-400">exp. {fmt(a.expected_cost_usd)}</p>
                </div>
                <span className={`text-xs font-bold px-2 py-1 rounded flex-shrink-0 ${
                  a.deviation_pct >= 100 ? 'bg-danger-100 text-danger-700' : 'bg-warning-100 text-warning-700'
                }`}>
                  +{a.deviation_pct.toFixed(0)}%
                </span>
              </div>
            ))}
          </div>
          <p className="text-xs text-gray-400 mt-3">
            Each row is a day where that service's spend exceeded its rolling-mean threshold.
            z-scores: {service_anomalies.map(a => `${a.service.split('/').pop()} z=${a.z_score > 0 ? '+' : ''}${a.z_score.toFixed(1)}`).join(' · ')}.
          </p>
        </div>
      )}

      {/* charts */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div className="card-base p-5">
          <h3 className="text-sm font-semibold text-gray-700 mb-4">Spend by service</h3>
          {summary.by_service.length === 0
            ? <p className="text-sm text-gray-400">No service data.</p>
            : <ServicePieChart services={summary.by_service}/>}
        </div>
        <div className="card-base p-5">
          <h3 className="text-sm font-semibold text-gray-700 mb-2">Daily spend</h3>
          {summary.daily_costs.length < 2
            ? <p className="text-sm text-gray-400">Not enough data.</p>
            : (
              <>
                <TrendLine data={summary.daily_costs} anomalies={anomaly_days}/>
                <div className="flex justify-between text-xs text-gray-400 mt-1">
                  <span>{summary.daily_costs[0]?.date}</span>
                  {anomaly_days.length > 0 && (
                    <span className="flex items-center gap-1 text-danger-400">
                      <span className="inline-block w-2 h-2 rounded-full bg-danger-400"/>anomaly
                    </span>
                  )}
                  <span>{summary.daily_costs[summary.daily_costs.length-1]?.date}</span>
                </div>
              </>
            )}
        </div>
      </div>

      {/* service cost trends */}
      {Object.keys(summary.daily_by_service ?? {}).length > 0 && (
        <div className="card-base p-5">
          <h3 className="text-sm font-semibold text-gray-700 mb-4">Service cost trends (top 5)</h3>
          <ServiceTrendChart
            dailyByService={summary.daily_by_service}
            byService={summary.by_service}
          />
        </div>
      )}

      {/* region breakdown */}
      {Object.keys(summary.by_region).length > 0 && (
        <div className="card-base p-5">
          <h3 className="text-sm font-semibold text-gray-700 mb-4">Spend by region</h3>
          <RegionBreakdown byRegion={summary.by_region}/>
        </div>
      )}

      {/* orphaned resources */}
      <OrphanPanel orphans={orphaned_resources}/>

      {/* recommendations */}
      {recommendations.length > 0 && (
        <div className="card-base p-5">
          <div className="flex items-center justify-between mb-4">
            <h3 className="text-sm font-semibold text-gray-700">Recommendations</h3>
            <span className="text-xs text-success-600 font-semibold">
              {fmt(totalSavings)} potential savings
            </span>
          </div>
          <div className="space-y-3">
            {recommendations.map((rec, i) => (
              <div key={i} className="border border-gray-100 rounded-lg overflow-hidden">
                <button
                  className="w-full flex items-center gap-3 px-4 py-3 text-left hover:bg-gray-50 transition-colors"
                  onClick={()=>setExpanded(expanded===String(i)?null:String(i))}>
                  {REC_ICONS[rec.type] ?? <Info className="w-4 h-4 text-gray-400"/>}
                  <div className="flex-1 min-w-0">
                    <p className="text-sm font-medium text-gray-800 truncate">{rec.title}</p>
                    <p className="text-xs text-gray-400">{rec.service}</p>
                  </div>
                  <span className={`text-xs px-2 py-0.5 rounded font-medium ${CONFIDENCE_BADGE[rec.confidence]??''}`}>
                    {rec.confidence}
                  </span>
                  {rec.estimated_savings_usd > 0 && (
                    <span className="text-sm font-semibold text-success-600 w-20 text-right flex-shrink-0">
                      save {fmt(rec.estimated_savings_usd)}
                    </span>
                  )}
                  {expanded===String(i) ? <ChevronUp className="w-4 h-4 text-gray-400 flex-shrink-0"/> : <ChevronDown className="w-4 h-4 text-gray-400 flex-shrink-0"/>}
                </button>
                {expanded===String(i) && (
                  <div className="px-4 pb-4 bg-gray-50 border-t border-gray-100">
                    <p className="text-sm text-gray-600 mt-3">{rec.action}</p>
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Kubernetes cluster breakdown */}
      {report.k8s_summary && <K8sPanel k8s={report.k8s_summary}/>}

      {/* rightsizing recommendations */}
      {report.rightsizing.length > 0 && <RightsizingPanel recs={report.rightsizing}/>}

      {/* RI/SP analysis (AWS only) */}
      {report.risp_analysis && <RISPPanel risp={report.risp_analysis} cloudType={report.cloud_type}/>}

      {/* Security & governance findings */}
      {report.governance_findings.length > 0 && <GovernancePanel findings={report.governance_findings}/>}

      {/* Duplicate S3 objects */}
      {report.duplicate_analysis && report.duplicate_analysis.total_duplicate_groups > 0 && (
        <DuplicatesPanel analysis={report.duplicate_analysis}/>
      )}

      {/* Data transfer / traffic costs */}
      {report.traffic_analysis && (
        report.traffic_analysis.total_egress_cost_usd > 0 ||
        report.traffic_analysis.total_cross_region_cost_usd > 0
      ) && (
        <TrafficPanel analysis={report.traffic_analysis}/>
      )}

      {/* Tag-based cost attribution */}
      <TagAttributionPanel accountId={accountId} orgId={orgId}/>

      {/* forecast */}
      {forecast && (
        <div className="card-base p-5 flex items-center gap-4">
          {TrendIcon}
          <div>
            <p className="text-sm font-medium text-gray-800">
              Next 30 days: {fmt(forecast.predicted_cost_usd)}
              <span className="text-xs text-gray-400 ml-2">
                ({fmt(forecast.confidence_low_usd)} – {fmt(forecast.confidence_high_usd)} confidence range)
              </span>
            </p>
            <p className="text-xs text-gray-400 mt-0.5 capitalize">{forecast.trend} trend</p>
          </div>
        </div>
      )}

      {report.error && <div className="alert alert-warning text-sm">{report.error}</div>}
    </div>
  );
};

// ── Account card ──────────────────────────────────────────────────────────────

const AccountCard: React.FC<{
  account:    CloudAccount;
  orgId:      string | null;
  selected:   boolean;
  loading:    boolean;
  onSelect:   () => void;
  onBudgetSet:(accountId: string, acctOrgId: string | null, patch: finopsApi.BudgetPatch) => void;
}> = ({ account, orgId, selected, loading, onSelect, onBudgetSet }) => {
  const [editBudget,  setEditBudget]  = useState(false);
  const [monthly,     setMonthly]     = useState(String(account.monthly_budget_usd  ?? ''));
  const [daily,       setDaily]       = useState(String(account.daily_budget_usd    ?? ''));
  const [threshold,   setThreshold]   = useState(String(account.alert_threshold_pct ?? '80'));

  const saveBudget = (e: React.FormEvent) => {
    e.preventDefault(); e.stopPropagation();
    const patch: finopsApi.BudgetPatch = {
      monthly_budget_usd:  monthly.trim()   === '' ? null : parseFloat(monthly),
      daily_budget_usd:    daily.trim()     === '' ? null : parseFloat(daily),
      alert_threshold_pct: threshold.trim() === '' ? null : parseFloat(threshold),
    };
    onBudgetSet(account.id, account.org_id ?? orgId, patch);
    setEditBudget(false);
  };

  return (
    <div onClick={onSelect}
      className={`w-full text-left p-4 rounded-xl border transition-all cursor-pointer ${
        selected ? 'border-primary-500 bg-primary-50 shadow-sm' : 'border-gray-200 hover:border-primary-300 bg-white'
      }`}>
      <div className="flex items-center justify-between mb-2">
        <span className={`text-xs font-bold px-2 py-0.5 rounded border ${CLOUD_COLORS[account.cloud_type]??''}`}>
          {CLOUD_LABEL[account.cloud_type]??account.cloud_type.toUpperCase()}
        </span>
        <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${
          account.status==='active'?'bg-success-100 text-success-700':'bg-gray-100 text-gray-500'
        }`}>{account.status}</span>
      </div>
      <p className="text-sm font-semibold text-gray-900 truncate">{account.alias}</p>
      {account.account_id && (
        <p className="text-xs text-gray-400 mt-0.5 truncate font-mono">{account.account_id}</p>
      )}

      {editBudget ? (
        <form onSubmit={saveBudget} onClick={e=>e.stopPropagation()} className="mt-3 space-y-2">
          <div>
            <label className="text-xs text-gray-400 block mb-0.5">Monthly budget (USD)</label>
            <input type="number" min="0" step="any" placeholder="e.g. 500"
              value={monthly} onChange={e=>setMonthly(e.target.value)} autoFocus
              className="w-full text-xs border border-gray-300 rounded px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
          </div>
          <div>
            <label className="text-xs text-gray-400 block mb-0.5">Daily budget (USD)</label>
            <input type="number" min="0" step="any" placeholder="e.g. 20"
              value={daily} onChange={e=>setDaily(e.target.value)}
              className="w-full text-xs border border-gray-300 rounded px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
          </div>
          <div>
            <label className="text-xs text-gray-400 block mb-0.5">Alert at % of monthly budget</label>
            <input type="number" min="1" max="100" step="1" placeholder="80"
              value={threshold} onChange={e=>setThreshold(e.target.value)}
              className="w-full text-xs border border-gray-300 rounded px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
            <p className="text-xs text-gray-400 mt-0.5">Sends an alert when projected spend reaches this %</p>
          </div>
          <div className="flex gap-2 pt-1">
            <button type="submit" className="text-xs bg-primary-500 text-white px-3 py-1 rounded hover:bg-primary-600">Save</button>
            <button type="button" onClick={e=>{e.stopPropagation();setEditBudget(false);}}
              className="text-xs text-gray-400 hover:text-gray-600">Cancel</button>
          </div>
        </form>
      ) : (
        <button onClick={e=>{e.stopPropagation();setEditBudget(true);
            setMonthly(String(account.monthly_budget_usd??''));
            setDaily(String(account.daily_budget_usd??''));
            setThreshold(String(account.alert_threshold_pct??'80'));
          }}
          className="mt-2 flex items-center gap-1 text-xs text-gray-400 hover:text-primary-600 transition-colors">
          <Target className="w-3 h-3"/>
          {account.monthly_budget_usd
            ? `Budget: ${fmt(account.monthly_budget_usd)}/mo${account.daily_budget_usd ? ` · ${fmt(account.daily_budget_usd)}/day` : ''}`
            : 'Set budgets & alerts'}
        </button>
      )}

      {loading && selected && (
        <div className="flex items-center gap-1.5 mt-2 text-xs text-primary-600">
          <RefreshCw className="w-3 h-3 animate-spin"/> Fetching costs…
        </div>
      )}
    </div>
  );
};

// ── Anomaly config panel ───────────────────────────────────────────────────────

const AnomalyConfigPanel: React.FC<{ accountId: string; orgId: string | null }> = ({ accountId }) => {
  const [open,      setOpen]      = useState(false);
  const [threshold, setThreshold] = useState('50');
  const [lookback,  setLookback]  = useState('7');
  const [saved,     setSaved]     = useState(false);
  const [loading,   setLoading]   = useState(false);

  useEffect(() => {
    if (!open) return;
    finopsApi.getAnomalyConfig(accountId).then(cfg => {
      setThreshold(String(cfg.threshold_pct));
      setLookback(String(cfg.lookback_days));
    }).catch(() => {});
  }, [open, accountId]);

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    try {
      await finopsApi.setAnomalyConfig(accountId, {
        threshold_pct: parseFloat(threshold),
        lookback_days: parseInt(lookback, 10),
      });
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch { /* ignore */ } finally { setLoading(false); }
  };

  return (
    <div className="card-base overflow-hidden">
      <button className="w-full flex items-center gap-3 px-5 py-4 hover:bg-gray-50 transition-colors"
        onClick={() => setOpen(!open)}>
        <AlertTriangle className="w-4 h-4 text-gray-400"/>
        <span className="text-sm font-semibold text-gray-700 flex-1 text-left">Anomaly detection settings</span>
        {open ? <ChevronUp className="w-4 h-4 text-gray-400"/> : <ChevronDown className="w-4 h-4 text-gray-400"/>}
      </button>

      {open && (
        <form onSubmit={save} className="px-5 pb-5 border-t border-gray-100">
          <p className="text-xs text-gray-400 mt-3 mb-4">
            A day is flagged as anomalous when its cost exceeds the period average by more than the threshold.
            Adjust this per-account to reduce false positives.
          </p>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-medium text-gray-600 mb-1">
                Threshold (% above average)
              </label>
              <input type="number" min="1" max="500" step="1" value={threshold}
                onChange={e => setThreshold(e.target.value)}
                className="w-full text-sm border border-gray-300 rounded-lg px-3 py-1.5 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
              <p className="text-xs text-gray-400 mt-1">
                Flag when daily cost is &gt;{threshold}% above mean. Default: 50
              </p>
            </div>
            <div>
              <label className="block text-xs font-medium text-gray-600 mb-1">
                Lookback window (days)
              </label>
              <input type="number" min="1" max="90" step="1" value={lookback}
                onChange={e => setLookback(e.target.value)}
                className="w-full text-sm border border-gray-300 rounded-lg px-3 py-1.5 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
              <p className="text-xs text-gray-400 mt-1">
                Days used to compute the baseline mean. Default: 7
              </p>
            </div>
          </div>
          <div className="flex items-center gap-3 mt-4">
            <button type="submit" disabled={loading}
              className="text-sm px-4 py-1.5 bg-primary-600 text-white rounded-lg hover:bg-primary-700 disabled:opacity-50">
              {loading ? 'Saving…' : 'Save'}
            </button>
            {saved && <span className="text-xs text-success-600">Saved — takes effect on next report refresh.</span>}
          </div>
        </form>
      )}
    </div>
  );
};

// ── Main page ─────────────────────────────────────────────────────────────────

const CostDashboardPage: React.FC = () => {
  const [accounts, setAccounts]         = useState<CloudAccount[]>([]);
  const [orgId, setOrgId]               = useState<string | null>(null);
  const [loadingAccts, setLoadingAccts] = useState(false);
  const [selected, setSelected]         = useState<CloudAccount | null>(null);
  const [report, setReport]             = useState<finopsApi.FinOpsReport | null>(null);
  const [loadingReport, setLoadingReport] = useState(false);
  const [reportError, setReportError]   = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      setLoadingAccts(true);
      try {
        const [personal, orgs] = await Promise.all([
          settingsApi.listPersonalCloudAccounts().catch(()=>[]),
          settingsApi.listMyOrgs().catch(()=>[]),
        ]);
        let orgAccts: CloudAccount[] = [];
        if (orgs.length > 0) {
          setOrgId(orgs[0].id);
          orgAccts = await settingsApi.listOrgCloudAccounts(orgs[0].id).catch(()=>[]);
        }
        setAccounts([...personal, ...orgAccts]);
      } finally { setLoadingAccts(false); }
    })();
  }, []);

  const fetchReport = useCallback(async (account: CloudAccount) => {
    setSelected(account); setReport(null); setReportError(null); setLoadingReport(true);
    try {
      const isOrg = orgId && account.org_id === orgId;
      const data  = isOrg
        ? await finopsApi.getOrgAccountReport(orgId, account.id)
        : await finopsApi.getPersonalAccountReport(account.id);
      setReport(data);
    } catch (e: unknown) {
      setReportError(e instanceof Error ? e.message : String(e));
    } finally { setLoadingReport(false); }
  }, [orgId]);

  const handleBudgetSet = useCallback(async (
    accountId: string, accountOrgId: string | null, patch: finopsApi.BudgetPatch,
  ) => {
    try {
      const updated = accountOrgId && orgId
        ? await finopsApi.setOrgAccountBudget(orgId, accountId, patch)
        : await finopsApi.setPersonalAccountBudget(accountId, patch);
      setAccounts(prev => prev.map(a => a.id === accountId ? {
        ...a,
        monthly_budget_usd:  updated.monthly_budget_usd,
        daily_budget_usd:    updated.daily_budget_usd,
        alert_threshold_pct: updated.alert_threshold_pct,
      } : a));
    } catch { /* ignore */ }
  }, [orgId]);

  return (
    <div className="space-y-6 animate-fadeIn">
      <div>
        <h1 className="text-3xl font-bold text-gray-900">Cost Dashboard</h1>
        <p className="text-sm text-gray-500 mt-1">Select a cloud account to generate a cost report.</p>
      </div>

      {loadingAccts ? (
        <p className="text-sm text-gray-400">Loading accounts…</p>
      ) : accounts.length === 0 ? (
        <div className="card-base p-10 text-center">
          <Cloud className="w-10 h-10 text-gray-200 mx-auto mb-3"/>
          <p className="text-gray-500 font-medium">No cloud accounts connected</p>
          <p className="text-sm text-gray-400 mt-1">
            Connect an account in{' '}
            <a href="/settings" className="text-primary-600 hover:underline">Settings → Cloud Accounts</a>.
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-3">
          {accounts.map(a => (
            <AccountCard key={a.id} account={a} orgId={orgId}
              selected={selected?.id===a.id} loading={loadingReport}
              onSelect={()=>fetchReport(a)} onBudgetSet={handleBudgetSet}/>
          ))}
        </div>
      )}

      {selected && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-gray-900">
              {selected.alias}
              <span className="ml-2 text-sm font-normal text-gray-400">
                {CLOUD_LABEL[selected.cloud_type]??selected.cloud_type.toUpperCase()}
              </span>
            </h2>
            <button onClick={()=>fetchReport(selected)} disabled={loadingReport}
              className="button-primary flex items-center gap-2 text-sm">
              <RefreshCw className={`w-4 h-4 ${loadingReport?'animate-spin':''}`}/>
              {loadingReport ? 'Fetching…' : 'Refresh report'}
            </button>
          </div>

          {reportError && <div className="alert alert-error text-sm">{reportError}</div>}
          {report && selected && <ReportView report={report} accountId={selected.id} orgId={selected.org_id}/>}
          {!report && !loadingReport && !reportError && (
            <div className="card-base p-10 text-center">
              <DollarSign className="w-8 h-8 text-gray-200 mx-auto mb-2"/>
              <p className="text-sm text-gray-400">Click an account above to load its cost report.</p>
            </div>
          )}

          {/* management panels — always visible once account selected */}
          <AnomalyConfigPanel accountId={selected.id} orgId={selected.org_id ?? orgId}/>
          <SchedulesPanel     accountId={selected.id}/>
          <AlertsPanel        accountId={selected.id}/>
        </div>
      )}
    </div>
  );
};

export default CostDashboardPage;
