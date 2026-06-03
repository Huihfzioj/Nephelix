import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { GitBranch, Loader2, RefreshCw, AlertCircle, Plus } from 'lucide-react';
import { StatusBadge } from '@/components/shared/StatusBadge';
import { apiClient, type PipelineRunSummary } from '@/api/client';

// Map a backend run status onto a StatusBadge variant + human label.
function statusBadge(status: string): { variant: 'running' | 'completed' | 'failed' | 'queued' | 'paused'; label: string } {
  switch (status) {
    case 'completed': return { variant: 'completed', label: 'completed' };
    case 'failed':    return { variant: 'failed',    label: 'failed' };
    case 'blocked':   return { variant: 'failed',    label: 'blocked' };
    case 'running':
    case 'resuming':
    case 'deploying': return { variant: 'running',   label: status };
    case 'pending':
    case 'queued':    return { variant: 'queued',    label: status };
    case 'awaiting_security_approval':     return { variant: 'paused', label: 'awaiting security' };
    case 'awaiting_extraction_approval':   return { variant: 'paused', label: 'awaiting review' };
    case 'awaiting_architecture_approval': return { variant: 'paused', label: 'awaiting architecture' };
    case 'awaiting_approval':              return { variant: 'paused', label: 'awaiting deploy' };
    default:          return { variant: 'queued', label: status };
  }
}

// Where to land when opening a run — jump to the step that needs attention.
function runDestination(run: PipelineRunSummary): string {
  switch (run.status) {
    case 'awaiting_approval':
      return `/pipeline/${run.run_id}/approval`;
    case 'awaiting_architecture_approval':
    case 'awaiting_extraction_approval':
      return `/pipeline/${run.run_id}/architecture`;
    default:
      return `/pipeline/${run.run_id}/source-analysis`;
  }
}

function fmtTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
}

const PipelineMonitorPage: React.FC = () => {
  const navigate = useNavigate();
  const [runs, setRuns] = useState<PipelineRunSummary[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    try {
      const res = await apiClient.listPipelineRuns({ limit: 100 });
      setRuns(res.runs);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load pipeline runs.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // Poll so in-flight runs update live (cheap GET; no per-run streaming here).
    const id = window.setInterval(load, 4000);
    return () => window.clearInterval(id);
  }, []);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-foreground">Pipelines</h1>
          <p className="text-sm text-muted-foreground mt-1">All pipeline runs, newest first</p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={load}
            className="p-2 rounded-lg text-muted-foreground hover:bg-gray-100"
            title="Refresh"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          </button>
          <button
            onClick={() => navigate('/pipeline/start')}
            className="nephele-gradient-cta text-white px-4 py-2 rounded-full text-sm font-semibold flex items-center gap-1.5"
          >
            <Plus className="w-4 h-4" /> New Pipeline
          </button>
        </div>
      </div>

      {error && (
        <div className="nephele-card border-red-200 bg-red-50 flex items-center gap-2 text-sm text-red-700">
          <AlertCircle className="w-4 h-4" /> {error}
        </div>
      )}

      {loading && !runs ? (
        <div className="flex items-center justify-center py-20 text-sm text-muted-foreground">
          <Loader2 className="w-5 h-5 animate-spin mr-2" /> Loading runs…
        </div>
      ) : runs && runs.length === 0 ? (
        <div className="nephele-card text-center py-16">
          <GitBranch className="w-10 h-10 text-accent mx-auto mb-3" />
          <p className="text-sm font-medium text-foreground">No pipeline runs yet</p>
          <p className="text-xs text-muted-foreground mt-1">Start one to see it tracked here.</p>
          <button
            onClick={() => navigate('/pipeline/start')}
            className="nephele-gradient-cta text-white px-6 py-2.5 rounded-full font-semibold mt-4 inline-flex items-center gap-1.5"
          >
            <Plus className="w-4 h-4" /> New Pipeline
          </button>
        </div>
      ) : (
        <div className="nephele-card p-0 overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-200 bg-gray-50/60">
                  <Th>Repository</Th><Th>Status</Th><Th>Stage</Th><Th>Progress</Th>
                  <Th>Cloud</Th><Th>Cost/mo</Th><Th>Started</Th><Th>Updated</Th>
                </tr>
              </thead>
              <tbody>
                {runs!.map((run) => {
                  const b = statusBadge(run.status);
                  return (
                    <tr
                      key={run.run_id}
                      onClick={() => navigate(runDestination(run))}
                      className="border-b border-gray-100 hover:bg-gray-50 cursor-pointer"
                    >
                      <td className="py-3 px-4">
                        <p className="font-medium text-foreground">{run.repository_name || '—'}</p>
                        <p className="text-xs text-muted-foreground truncate max-w-[260px]" title={run.repo_url}>
                          {run.repo_url}
                        </p>
                        {run.error && (
                          <p className="text-xs text-red-600 truncate max-w-[260px]" title={run.error}>
                            {run.error}
                          </p>
                        )}
                      </td>
                      <td className="py-3 px-4"><StatusBadge variant={b.variant} label={b.label} /></td>
                      <td className="py-3 px-4 font-mono text-xs text-muted-foreground">{run.stage || '—'}</td>
                      <td className="py-3 px-4">
                        <div className="flex items-center gap-2 min-w-[120px]">
                          <div className="flex-1 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                            <div className="h-full nephele-gradient-cta rounded-full" style={{ width: `${run.progress ?? 0}%` }} />
                          </div>
                          <span className="text-xs text-muted-foreground">{run.progress ?? 0}%</span>
                        </div>
                      </td>
                      <td className="py-3 px-4 uppercase text-xs text-muted-foreground">{run.cloud_provider}</td>
                      <td className="py-3 px-4 text-muted-foreground">
                        {run.cost_estimate != null ? `$${run.cost_estimate.toFixed(2)}` : '—'}
                      </td>
                      <td className="py-3 px-4 text-xs text-muted-foreground">{fmtTime(run.created_at)}</td>
                      <td className="py-3 px-4 text-xs text-muted-foreground">{fmtTime(run.updated_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
};

function Th({ children }: { children: React.ReactNode }) {
  return <th className="text-left py-2.5 px-4 font-semibold text-foreground">{children}</th>;
}

export default PipelineMonitorPage;
