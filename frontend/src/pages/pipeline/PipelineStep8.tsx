/**
 * PipelineStep8 — Deployment outcome (observability stage).
 *
 * Renders the REAL `deployment_report` from the observability node: the
 * terraform-apply result (or plan-only dry run), outputs, an event timeline,
 * and any rollback. v1 is INFRA-ONLY — "LIVE" means the cluster/DB/networking
 * was provisioned, not that the app is reachable (no public URL yet).
 */
import React, { useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  AlertCircle, AlertTriangle, CheckCircle2, DollarSign, ExternalLink, Loader2, Monitor, RotateCcw, Server,
} from 'lucide-react';
import { usePipelineRun } from '@/hooks/usePipelineRun';
import type { DeploymentReportPayload } from '@/api/client';

const STATUS_UI: Record<string, { label: string; tone: string; icon: React.ReactNode; blurb: string }> = {
  live: {
    label: 'Infrastructure Live',
    tone: 'text-accent border-accent/30 bg-accent/5',
    icon: <CheckCircle2 className="w-6 h-6 text-accent" />,
    blurb: 'The generated Terraform was applied — cluster, database and networking are provisioned. App workloads are not deployed yet (v1 is infra-only).',
  },
  rolled_back: {
    label: 'Rolled Back',
    tone: 'text-orange-600 border-orange-200 bg-orange-50',
    icon: <RotateCcw className="w-6 h-6 text-orange-500" />,
    blurb: 'The apply failed and partially-created resources were destroyed to avoid orphaned, billable infrastructure.',
  },
  failed: {
    label: 'Deployment Failed',
    tone: 'text-red-600 border-red-200 bg-red-50',
    icon: <AlertCircle className="w-6 h-6 text-red-600" />,
    blurb: 'The deployment did not complete. See the error and event timeline below.',
  },
  deploying: {
    label: 'Deploying…',
    tone: 'text-blue-600 border-blue-200 bg-blue-50',
    icon: <Loader2 className="w-6 h-6 text-blue-500 animate-spin" />,
    blurb: 'Terraform apply is in progress.',
  },
  pending: {
    label: 'Dry Run (not deployed)',
    tone: 'text-gray-600 border-gray-200 bg-gray-50',
    icon: <Server className="w-6 h-6 text-gray-500" />,
    blurb: 'Deploy is disabled, so no resources were created. Enable deploy to perform a real apply.',
  },
};

const EVENT_TONE: Record<string, string> = {
  apply_succeeded: 'text-accent', live: 'text-accent', rolled_back: 'text-orange-600',
  apply_failed: 'text-red-600', aborted: 'text-red-600', health_failed: 'text-red-600',
};

const PipelineStep8: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading } = usePipelineRun(runId);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  const report: DeploymentReportPayload | null = runData?.deployment_report ?? null;
  const ui = report ? (STATUS_UI[report.status] ?? STATUS_UI.pending) : null;
  const outputs = report?.outputs ? Object.entries(report.outputs) : [];

  return (
    <div className="max-w-3xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Deployment</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Result of applying the approved infrastructure (observability stage)
        </p>
      </div>

      {!report && loading && (
        <div className="flex flex-col items-center justify-center py-20 space-y-3">
          <Loader2 className="w-8 h-8 text-accent animate-spin" />
          <p className="text-sm text-muted-foreground">
            Waiting for the deployment stage — current stage{' '}
            <span className="font-mono">{runData?.stage || 'queued'}</span>.
          </p>
        </div>
      )}

      {!report && !loading && (
        <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700 flex items-start gap-2">
          <AlertTriangle className="w-4 h-4 mt-0.5" />
          <span>No deployment report yet. It appears once the <span className="font-mono">observability</span> stage runs (after deploy approval).</span>
        </div>
      )}

      {report && ui && (
        <>
          {/* Status banner */}
          <div className={`nephele-card flex items-start gap-4 ${ui.tone}`}>
            {ui.icon}
            <div className="flex-1">
              <div className="flex items-center gap-2">
                <p className="text-lg font-semibold text-foreground">{ui.label}</p>
                <span className="text-xs uppercase font-mono px-2 py-0.5 rounded bg-white/60 border border-current/20">
                  {report.cloud || 'cloud'}
                </span>
                {report.dry_run && (
                  <span className="text-xs px-2 py-0.5 rounded-full bg-gray-100 text-gray-600">dry run</span>
                )}
              </div>
              <p className="text-sm text-muted-foreground mt-1">{ui.blurb}</p>
              {report.error && (
                <p className="text-xs text-red-600 mt-2 font-mono break-words">{report.error}</p>
              )}
            </div>
          </div>

          {/* App reachability (phases B–D) */}
          {(report.app_deployed || report.app_url || report.app_deploy_error) && (
            <div className={`nephele-card flex items-start gap-3 ${
              report.app_reachable ? 'border-accent/30 bg-accent/5' : 'border-orange-200 bg-orange-50'
            }`}>
              <ExternalLink className={`w-5 h-5 mt-0.5 ${report.app_reachable ? 'text-accent' : 'text-orange-500'}`} />
              <div className="flex-1 min-w-0">
                <p className="text-sm font-semibold text-foreground">
                  {report.app_reachable ? 'Application is reachable'
                    : report.app_deployed ? 'Application deployed (exposing…)'
                    : 'Application deploy incomplete'}
                </p>
                {report.app_url && (
                  <a href={report.app_url} target="_blank" rel="noreferrer"
                     className="text-sm text-accent hover:underline font-mono break-all">
                    {report.app_url}
                  </a>
                )}
                {report.app_deploy_error && (
                  <p className="text-xs text-orange-700 mt-1 break-words">{report.app_deploy_error}</p>
                )}
                {(report.images_pushed?.length ?? 0) > 0 && (
                  <p className="text-xs text-muted-foreground mt-1">
                    Images pushed: {report.images_pushed!.length}
                  </p>
                )}
              </div>
            </div>
          )}

          {/* Quick stats */}
          <div className="grid grid-cols-2 md:grid-cols-3 gap-4">
            <Stat label="Resources" value={String(report.resources_created)} />
            <Stat label="Applied" value={report.applied ? 'yes' : 'no'} />
            <Stat label="Duration" value={`${report.duration_seconds}s`} />
          </div>

          {/* Outputs */}
          {outputs.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-3">Outputs</h2>
              <div className="space-y-2">
                {outputs.map(([k, v]) => (
                  <div key={k} className="flex items-start justify-between gap-3 py-1.5 text-sm border-b border-gray-100 last:border-0">
                    <span className="font-mono text-muted-foreground">{k}</span>
                    <span className="font-mono text-foreground break-all text-right">{String(v)}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Event timeline */}
          {report.events.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-3">Timeline</h2>
              <ol className="space-y-2">
                {report.events.map((e, i) => (
                  <li key={i} className="flex items-start gap-3 text-sm">
                    <span className="font-mono text-xs text-muted-foreground whitespace-nowrap mt-0.5">
                      {e.ts.slice(11, 19)}
                    </span>
                    <span className={`font-medium ${EVENT_TONE[e.kind] ?? 'text-foreground'}`}>
                      {e.kind.replace(/_/g, ' ')}
                    </span>
                    {e.detail && <span className="text-muted-foreground">— {e.detail}</span>}
                  </li>
                ))}
              </ol>
            </div>
          )}

          {report.remediations.length > 0 && (
            <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700">
              Remediation taken: {report.remediations.join(', ')}.
            </div>
          )}

          {report.state_backend_ref && (
            <p className="text-xs text-muted-foreground font-mono break-all">
              state: {report.state_backend_ref}
            </p>
          )}
        </>
      )}

      <div className="flex items-center justify-center gap-4 flex-wrap pt-2">
        <button onClick={() => { window.scrollTo(0, 0); navigate(`/observability/${runId}`); }} className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-accent text-accent hover:bg-accent/5 transition-colors flex items-center gap-2">
          <Monitor className="w-4 h-4" /> Go to Observability
        </button>
        <button onClick={() => { window.scrollTo(0, 0); navigate('/costs'); }} className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-gray-400 text-gray-600 hover:bg-gray-50 transition-colors flex items-center gap-2">
          <DollarSign className="w-4 h-4" /> Go to FinOps
        </button>
        <button onClick={() => { window.scrollTo(0, 0); navigate('/dashboard'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all">
          Back to Dashboard
        </button>
      </div>
    </div>
  );
};

const Stat: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div className="nephele-card">
    <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{label}</p>
    <p className="text-2xl font-bold text-foreground mt-1">{value}</p>
  </div>
);

export default PipelineStep8;
