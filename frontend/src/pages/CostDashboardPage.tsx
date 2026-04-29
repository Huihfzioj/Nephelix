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
  volume:           '💾',
  ip:               '🌐',
  stopped_instance: '⏸️',
  snapshot:         '📸',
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
  const totalWaste = orphans.reduce((s,o)=>s+o.estimated_monthly_cost_usd, 0);
  return (
    <div className="card-base p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-gray-700">Orphaned resources</h3>
        <span className="text-xs text-danger-600 font-semibold">
          {fmt(totalWaste)}/mo wasted
        </span>
      </div>
      <div className="space-y-2">
        {orphans.map((o, i) => (
          <div key={i} className="flex items-start gap-3 py-2 border-b border-gray-50 last:border-0">
            <span className="text-base flex-shrink-0">{ORPHAN_ICONS[o.resource_type] ?? '🔧'}</span>
            <div className="flex-1 min-w-0">
              <p className="text-sm font-medium text-gray-800 truncate">{o.name}</p>
              <p className="text-xs text-gray-400">{o.reason}</p>
              <p className="text-xs text-gray-400">{o.region}</p>
            </div>
            {o.estimated_monthly_cost_usd > 0 && (
              <span className="text-sm font-semibold text-danger-600 flex-shrink-0">
                {fmt(o.estimated_monthly_cost_usd)}/mo
              </span>
            )}
          </div>
        ))}
      </div>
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

const ReportView: React.FC<{ report: finopsApi.FinOpsReport }> = ({ report }) => {
  const [expanded, setExpanded] = useState<string | null>(null);
  const { summary, recommendations, forecast, anomaly_days, comparison,
          budget_usd, orphaned_resources, tag_coverage } = report;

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

      {/* region breakdown */}
      {Object.keys(summary.by_region).length > 0 && (
        <div className="card-base p-5">
          <h3 className="text-sm font-semibold text-gray-700 mb-4">Spend by region</h3>
          <RegionBreakdown byRegion={summary.by_region}/>
        </div>
      )}

      {/* orphaned resources */}
      {orphaned_resources.length > 0 && <OrphanPanel orphans={orphaned_resources}/>}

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
  onBudgetSet:(accountId: string, orgId: string | null, budget: number | null) => void;
}> = ({ account, orgId, selected, loading, onSelect, onBudgetSet }) => {
  const [editBudget, setEditBudget] = useState(false);
  const [budgetInput, setBudgetInput] = useState(String(account.monthly_budget_usd ?? ''));

  const saveBudget = (e: React.FormEvent) => {
    e.preventDefault(); e.stopPropagation();
    onBudgetSet(account.id, account.org_id ?? orgId, budgetInput.trim()==='' ? null : parseFloat(budgetInput));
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
        <form onSubmit={saveBudget} onClick={e=>e.stopPropagation()} className="mt-2 flex gap-1">
          <input type="number" min="0" step="any" placeholder="Budget USD" value={budgetInput}
            onChange={e=>setBudgetInput(e.target.value)} autoFocus
            className="flex-1 text-xs border border-gray-300 rounded px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary-400"/>
          <button type="submit" className="text-xs bg-primary-500 text-white px-2 py-1 rounded">Save</button>
          <button type="button" onClick={e=>{e.stopPropagation();setEditBudget(false);}}
            className="text-xs text-gray-400 px-1">✕</button>
        </form>
      ) : (
        <button onClick={e=>{e.stopPropagation();setEditBudget(true);setBudgetInput(String(account.monthly_budget_usd??''));}}
          className="mt-2 flex items-center gap-1 text-xs text-gray-400 hover:text-primary-600 transition-colors">
          <Target className="w-3 h-3"/>
          {account.monthly_budget_usd ? `Budget: ${fmt(account.monthly_budget_usd)}/mo` : 'Set budget'}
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
    accountId: string, accountOrgId: string | null, budget: number | null,
  ) => {
    try {
      const updated = accountOrgId && orgId
        ? await finopsApi.setOrgAccountBudget(orgId, accountId, budget)
        : await finopsApi.setPersonalAccountBudget(accountId, budget);
      setAccounts(prev => prev.map(a => a.id === accountId
        ? { ...a, monthly_budget_usd: updated.monthly_budget_usd } : a));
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
          {report && <ReportView report={report}/>}
          {!report && !loadingReport && !reportError && (
            <div className="card-base p-10 text-center">
              <DollarSign className="w-8 h-8 text-gray-200 mx-auto mb-2"/>
              <p className="text-sm text-gray-400">Click an account above to load its cost report.</p>
            </div>
          )}

          {/* management panels — always visible once account selected */}
          <SchedulesPanel accountId={selected.id}/>
          <AlertsPanel    accountId={selected.id}/>
        </div>
      )}
    </div>
  );
};

export default CostDashboardPage;
