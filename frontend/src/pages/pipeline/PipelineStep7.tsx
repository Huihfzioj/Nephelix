/**
 * PipelineStep7 — Infrastructure deployment (live).
 *
 * Shows the REAL observability/deploy stage: status, the actual event timeline
 * (terraform apply → image build → workloads → expose → probe), the app URL,
 * and the terraform outputs — all from `deployment_report`. No mock data.
 */
import React, { useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  AlertCircle, Check, Loader2, ExternalLink, RotateCcw, Server,
} from 'lucide-react';
import { usePipelineRun } from '@/hooks/usePipelineRun';
import type { DeploymentReportPayload } from '@/api/client';

const STATUS_UI: Record<string, { label: string; tone: string; icon: React.ReactNode }> = {
  live: { label: 'Infrastructure Live', tone: 'text-accent border-accent/30 bg-accent/5', icon: <Check className="w-5 h-5 text-accent" /> },
  deploying: { label: 'Deploying…', tone: 'text-blue-600 border-blue-200 bg-blue-50', icon: <Loader2 className="w-5 h-5 text-blue-500 animate-spin" /> },
  rolled_back: { label: 'Rolled Back', tone: 'text-orange-600 border-orange-200 bg-orange-50', icon: <RotateCcw className="w-5 h-5 text-orange-500" /> },
  failed: { label: 'Deployment Failed', tone: 'text-red-600 border-red-200 bg-red-50', icon: <AlertCircle className="w-5 h-5 text-red-600" /> },
  pending: { label: 'Dry Run (not deployed)', tone: 'text-gray-600 border-gray-200 bg-gray-50', icon: <Server className="w-5 h-5 text-gray-500" /> },
};

const PipelineStep7: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading, error } = usePipelineRun(runId);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  const report: DeploymentReportPayload | null = runData?.deployment_report ?? null;
  const ui = report ? (STATUS_UI[report.status] ?? STATUS_UI.pending) : null;
  const outputs = report?.outputs ? Object.entries(report.outputs) : [];
  // Deployment runs (observability node) after approval; until then it's queued.
  const deploying = runData?.stage === 'observability' && runData?.status !== 'completed';

  if (!runId) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <AlertCircle className="w-10 h-10 text-orange-500 mx-auto" />
        <h1 className="text-xl font-semibold">No pipeline run selected</h1>
        <button onClick={() => navigate('/pipeline/start')} className="nephele-gradient-cta text-white px-6 py-2.5 rounded-full font-semibold">Go to Step 1</button>
      </div>
    );
  }
  if (error) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <AlertCircle className="w-10 h-10 text-red-500 mx-auto" />
        <p className="text-sm text-muted-foreground">{error}</p>
      </div>
    );
  }
  if (loading && !runData) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <Loader2 className="w-10 h-10 text-accent mx-auto animate-spin" />
        <p className="text-sm text-muted-foreground">Loading pipeline run…</p>
      </div>
    );
  }

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Infrastructure Deployment</h1>
        <p className="text-sm text-muted-foreground mt-1">
          The observability stage applies the approved infrastructure and reports the result.
        </p>
      </div>

      {!report && (deploying || runData?.status === 'awaiting_approval') && (
        <div className="rounded-lg border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-700 flex items-center gap-2">
          <Loader2 className="w-4 h-4 animate-spin" />
          {runData?.status === 'awaiting_approval'
            ? 'Approve at the gate to start the deployment.'
            : 'Deployment in progress — results will appear here as the stage runs.'}
        </div>
      )}
      {!report && !deploying && runData?.status !== 'awaiting_approval' && (
        <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700 flex items-center gap-2">
          <AlertCircle className="w-4 h-4" />
          No deployment yet — current stage <span className="font-mono">{runData?.stage || 'queued'}</span>.
        </div>
      )}

      {report && ui && (
        <>
          <div className={`nephele-card flex items-start gap-3 ${ui.tone}`}>
            {ui.icon}
            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-2">
                <p className="text-lg font-semibold text-foreground">{ui.label}</p>
                <span className="text-xs uppercase font-mono px-2 py-0.5 rounded bg-white/60 border border-current/20">{report.cloud || 'cloud'}</span>
                {report.dry_run && <span className="text-xs px-2 py-0.5 rounded-full bg-gray-100 text-gray-600">dry run</span>}
              </div>
              <p className="text-sm text-muted-foreground mt-1">
                {report.resources_created} resource(s) · {report.duration_seconds}s
              </p>
              {report.error && <p className="text-xs text-red-600 mt-2 font-mono break-words">{report.error}</p>}
              {report.app_url && (
                <p className="mt-2 text-sm">
                  <a href={report.app_url} target="_blank" rel="noreferrer" className="text-accent hover:underline font-mono inline-flex items-center gap-1">
                    {report.app_url} <ExternalLink className="w-3.5 h-3.5" />
                  </a>
                  <span className={`ml-2 text-xs ${report.app_reachable ? 'text-green-600' : 'text-orange-600'}`}>
                    {report.app_reachable ? '● reachable' : '○ exposing…'}
                  </span>
                </p>
              )}
              {report.app_deploy_error && !report.app_url && (
                <p className="text-xs text-orange-700 mt-1 break-words">{report.app_deploy_error}</p>
              )}
            </div>
          </div>

          {(report.events?.length ?? 0) > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4">Deployment Timeline</h2>
              <div className="space-y-0">
                {report.events.map((e, i) => (
                  <div key={i} className="flex gap-4">
                    <div className="flex flex-col items-center">
                      <div className="w-8 h-8 rounded-full flex items-center justify-center shrink-0 bg-accent/10 text-accent">
                        <Check className="w-4 h-4" />
                      </div>
                      {i < report.events.length - 1 && <div className="w-px h-full min-h-[20px] bg-gray-200" />}
                    </div>
                    <div className="pb-4 flex-1">
                      <div className="flex items-center justify-between gap-3">
                        <p className="text-sm font-medium text-foreground">{e.kind.replace(/_/g, ' ')}</p>
                        <span className="text-xs text-muted-foreground font-mono whitespace-nowrap">{e.ts.slice(11, 19)}</span>
                      </div>
                      {e.detail && <p className="text-xs text-muted-foreground mt-0.5 break-words">{e.detail}</p>}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {outputs.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-3">Outputs</h2>
              <div className="space-y-2">
                {outputs.map(([k, v]) => (
                  <div key={k} className="flex items-start justify-between gap-3 py-1.5 border-b border-gray-100 last:border-0 text-sm">
                    <span className="font-mono text-muted-foreground">{k}</span>
                    <span className="font-mono text-foreground break-all text-right">{String(v)}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}

      <div className="flex items-center justify-between flex-wrap gap-3">
        <button onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/post-deploy`); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">
          Post-Deploy Summary
        </button>
        <div className="flex gap-2 flex-wrap">
          <NextStepCard title="Observability" onClick={() => { window.scrollTo(0, 0); navigate(`/observability/${runId}`); }} />
          <NextStepCard title="Deployments" onClick={() => { window.scrollTo(0, 0); navigate('/deployments'); }} />
          <NextStepCard title="Dashboard" onClick={() => { window.scrollTo(0, 0); navigate('/dashboard'); }} />
        </div>
      </div>
    </div>
  );
};

const NextStepCard: React.FC<{ title: string; onClick: () => void }> = ({ title, onClick }) => (
  <button onClick={onClick} className="px-4 py-2 rounded-lg border border-gray-200 hover:border-accent/30 hover:bg-accent/5 text-sm font-medium text-foreground hover:text-accent transition-all inline-flex items-center gap-1">
    {title}
  </button>
);

export default PipelineStep7;
