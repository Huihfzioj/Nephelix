import React from 'react';
import { useNavigate } from 'react-router-dom';
import { usePipelineStore } from '../store/pipelineStore';
import { apiClient, type PipelineRunSummary } from '../api/client';
import { mockPipelineRuns, type DemoPipelineRun, type DemoPipelineStatus } from '../data/mockData';
import {
  Play,
  CheckCircle,
  Clock,
  AlertTriangle,
  XCircle,
  ArrowRight,
  GitBranch,
  Cloud,
  DollarSign,
  Activity,
} from 'lucide-react';

// ── Status configuration ────────────────────────────────────────────────────

const STATUS_CONFIG: Record<
  DemoPipelineStatus,
  { label: string; bg: string; text: string; border: string; icon: React.ReactNode }
> = {
  running: {
    label: 'Running',
    bg: 'bg-primary-100',
    text: 'text-primary-600',
    border: 'border-primary-200',
    icon: <Play className="w-3.5 h-3.5" />,
  },
  completed: {
    label: 'Completed',
    bg: 'bg-success-100',
    text: 'text-success-600',
    border: 'border-success-200',
    icon: <CheckCircle className="w-3.5 h-3.5" />,
  },
  awaiting_approval: {
    label: 'Awaiting Approval',
    bg: 'bg-warning-100',
    text: 'text-warning-600',
    border: 'border-warning-200',
    icon: <AlertTriangle className="w-3.5 h-3.5" />,
  },
  failed: {
    label: 'Failed',
    bg: 'bg-danger-100',
    text: 'text-danger-600',
    border: 'border-danger-200',
    icon: <XCircle className="w-3.5 h-3.5" />,
  },
  pending: {
    label: 'Pending',
    bg: 'bg-gray-100',
    text: 'text-gray-500',
    border: 'border-gray-200',
    icon: <Clock className="w-3.5 h-3.5" />,
  },
};

const CLOUD_COLORS: Record<string, string> = {
  AWS: 'text-warning-600',
  GCP: 'text-primary-600',
  Azure: 'text-primary-800',
};

// ── Sub-components ───────────────────────────────────────────────────────────

interface StatCardProps {
  label: string;
  value: number;
  color?: string;
  icon: React.ReactNode;
  accent?: string;
}

const StatCard: React.FC<StatCardProps> = ({ label, value, color, icon, accent }) => (
  <div
    className={`card-base flex flex-col gap-3 ${
      accent ? `border-l-4 ${accent}` : 'border-l-4 border-transparent'
    }`}
  >
    <div className="flex items-center justify-between">
      <span className="text-xs font-semibold uppercase tracking-wider text-gray-400">{label}</span>
      <span className={color || 'text-gray-400'}>{icon}</span>
    </div>
    <p className={`text-3xl font-bold ${color || 'text-gray-900'}`}>{value}</p>
  </div>
);

interface RunRowProps {
  run: DemoPipelineRun;
  onOpen: (id: string) => void;
}

const RunRow: React.FC<RunRowProps> = ({ run, onOpen }) => {
  const cfg = STATUS_CONFIG[run.status];
  const cloudColor = CLOUD_COLORS[run.cloudProvider] ?? 'text-gray-500';

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={() => onOpen(run.id)}
      onKeyDown={(e) => e.key === 'Enter' && onOpen(run.id)}
      className="flex items-center justify-between px-5 py-4 rounded-xl border border-gray-100
        hover:border-primary-200 hover:bg-primary-50/40 transition-all cursor-pointer group
        focus:outline-none focus:ring-2 focus:ring-primary-400"
    >
      {/* Left — repo info */}
      <div className="flex items-center gap-4 min-w-0">
        <div
          className={`w-10 h-10 rounded-full flex items-center justify-center flex-shrink-0
            ${cfg.bg} ${cfg.text}`}
        >
          {cfg.icon}
        </div>
        <div className="min-w-0">
          <p className="text-sm font-semibold text-gray-900 truncate">{run.repositoryName}</p>
          <div className="flex items-center gap-2 mt-0.5">
            <GitBranch className="w-3 h-3 text-gray-400 flex-shrink-0" />
            <p className="text-xs text-gray-400 truncate">{run.repositoryUrl}</p>
          </div>
        </div>
      </div>

      {/* Right — status + cost + progress + arrow */}
      <div className="flex items-center gap-6 flex-shrink-0 ml-4">
        {/* Status badge */}
        <span
          className={`hidden sm:inline-flex items-center gap-1.5 text-xs font-semibold
            px-2.5 py-1 rounded-full border ${cfg.bg} ${cfg.text} ${cfg.border}`}
        >
          {cfg.icon}
          {cfg.label}
        </span>

        {/* Cloud + cost */}
        <div className="hidden md:flex flex-col items-end gap-0.5">
          <span className={`text-xs font-semibold ${cloudColor} flex items-center gap-1`}>
            <Cloud className="w-3 h-3" /> {run.cloudProvider}
          </span>
          {run.costEstimate ? (
            <span className="text-xs text-gray-400 flex items-center gap-0.5">
              <DollarSign className="w-2.5 h-2.5" />
              {run.costEstimate.toLocaleString()}/mo
            </span>
          ) : null}
        </div>

        {/* Progress bar */}
        <div className="w-24 hidden sm:block">
          <div className="w-full h-1.5 rounded-full bg-gray-100 overflow-hidden">
            <div
              className={`h-full rounded-full transition-all ${
                run.status === 'completed'
                  ? 'bg-success-500'
                  : run.status === 'failed'
                  ? 'bg-danger-500'
                  : run.status === 'awaiting_approval'
                  ? 'bg-warning-500'
                  : 'bg-primary-500'
              }`}
              style={{ width: `${run.progress}%` }}
            />
          </div>
          <p className="text-xs text-gray-400 text-center mt-1">{run.progress}%</p>
        </div>

        <ArrowRight className="w-4 h-4 text-gray-300 opacity-0 group-hover:opacity-100 transition-opacity" />
      </div>
    </div>
  );
};

// Map a backend status onto the demo status vocabulary the UI renders.
const mapStatus = (status: string): DemoPipelineStatus => {
  switch (status) {
    case 'completed':
      return 'completed';
    case 'failed':
      return 'failed';
    case 'awaiting_approval':
    case 'awaiting_architecture_approval':
      return 'awaiting_approval';
    case 'running':
    case 'resuming':
      return 'running';
    default:
      return 'pending';
  }
};

const mapCloud = (provider: string): string => {
  const p = (provider || '').toLowerCase();
  if (p === 'gcp') return 'GCP';
  if (p === 'azure') return 'Azure';
  return 'AWS';
};

const summaryToRun = (r: PipelineRunSummary): DemoPipelineRun => ({
  id: r.run_id,
  repositoryName: r.repository_name || r.repo_url.split('/').pop() || r.repo_url,
  repositoryUrl: r.repo_url,
  status: mapStatus(r.status),
  currentStep: r.stage,
  startedAt: r.created_at ?? new Date().toISOString(),
  progress: r.progress ?? 0,
  cloudProvider: mapCloud(r.cloud_provider),
  costEstimate: r.cost_estimate ?? undefined,
});

// ── Main page ────────────────────────────────────────────────────────────────

const DashboardPage: React.FC = () => {
  const navigate = useNavigate();
  const { getAllRuns } = usePipelineStore();

  // Persisted runs fetched from the backend (survive refresh / restart).
  const [persistedRuns, setPersistedRuns] = React.useState<PipelineRunSummary[] | null>(null);

  React.useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const res = await apiClient.listPipelineRuns({ limit: 100 });
        if (!cancelled) setPersistedRuns(res.runs);
      } catch {
        if (!cancelled) setPersistedRuns([]);
      }
    };
    load();
    // Refresh periodically so in-flight runs advance on the dashboard.
    const interval = setInterval(load, 5000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  // Prefer persisted runs from the backend; then any in-memory store runs;
  // fall back to demo data so the page is never blank on first load.
  const storeRuns = getAllRuns();
  const runs: DemoPipelineRun[] =
    persistedRuns && persistedRuns.length > 0
      ? persistedRuns.map(summaryToRun)
      : storeRuns.length > 0
      ? storeRuns.map((r) => ({
          id: r.run_id,
          repositoryName: r.repo_url.split('/').pop() ?? r.repo_url,
          repositoryUrl: r.repo_url,
          status: mapStatus(r.status as string),
          currentStep: r.stage,
          startedAt: new Date().toISOString(),
          progress: r.status === 'completed' ? 100 : r.status === 'failed' ? 0 : 50,
          cloudProvider: 'AWS',
        }))
      : mockPipelineRuns;

  const stats = {
    total: runs.length,
    completed: runs.filter((r) => r.status === 'completed').length,
    running: runs.filter((r) => r.status === 'running').length,
    awaiting: runs.filter((r) => r.status === 'awaiting_approval').length,
    failed: runs.filter((r) => r.status === 'failed').length,
  };

  return (
    <div className="space-y-8 animate-fadeIn">
      {/* ── Header ─────────────────────────────────────────────────────── */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">Dashboard</h1>
          <p className="text-sm text-gray-500 mt-1">
            Monitor your pipeline runs and infrastructure deployments
          </p>
        </div>

        <button
          id="start-pipeline-btn"
          onClick={() => navigate('/new-deployment')}
          className="inline-flex items-center gap-2 px-6 py-3 rounded-xl
            bg-primary-600 text-white font-semibold text-sm shadow-md
            hover:bg-primary-700 active:scale-95 transition-all focus:outline-none
            focus:ring-2 focus:ring-primary-500 focus:ring-offset-2"
        >
          <Play className="w-4 h-4" />
          Start New Pipeline
        </button>
      </div>

      {/* ── Stats grid ─────────────────────────────────────────────────── */}
      <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
        <StatCard
          label="Total Runs"
          value={stats.total}
          color="text-gray-900"
          icon={<Activity className="w-4 h-4" />}
          accent="border-gray-700"
        />
        <StatCard
          label="Completed"
          value={stats.completed}
          color="text-success-600"
          icon={<CheckCircle className="w-4 h-4" />}
          accent="border-success-500"
        />
        <StatCard
          label="Running"
          value={stats.running}
          color="text-primary-600"
          icon={<Play className="w-4 h-4" />}
          accent="border-primary-500"
        />
        <StatCard
          label="Awaiting"
          value={stats.awaiting}
          color="text-warning-600"
          icon={<AlertTriangle className="w-4 h-4" />}
          accent="border-warning-500"
        />
        <StatCard
          label="Failed"
          value={stats.failed}
          color="text-danger-600"
          icon={<XCircle className="w-4 h-4" />}
          accent="border-danger-500"
        />
      </div>

      {/* ── Pipeline runs list ──────────────────────────────────────────── */}
      <div className="card-base">
        <div className="flex items-center justify-between mb-5">
          <h2 className="text-lg font-semibold text-gray-900">Recent Pipeline Runs</h2>
          <span className="text-xs font-medium text-gray-400 bg-gray-100 px-2.5 py-1 rounded-full">
            {runs.length} run{runs.length !== 1 ? 's' : ''}
          </span>
        </div>

        {runs.length === 0 ? (
          <div className="text-center py-16">
            <Activity className="w-10 h-10 text-gray-200 mx-auto mb-3" />
            <p className="text-gray-400 text-sm font-medium">No pipeline runs yet</p>
            <button
              onClick={() => navigate('/new-deployment')}
              className="mt-4 text-sm font-semibold text-primary-600 hover:text-primary-700 transition-colors"
            >
              Start your first pipeline →
            </button>
          </div>
        ) : (
          <div className="space-y-2">
            {runs.map((run) => (
              <RunRow
                key={run.id}
                run={run}
                onOpen={(id) => navigate(`/pipeline/${id}`)}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
};

export default DashboardPage;
