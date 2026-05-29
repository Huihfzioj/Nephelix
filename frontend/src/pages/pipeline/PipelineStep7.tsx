import React, { useEffect, useMemo } from 'react';
import { mockDeployment } from '@/data/mockData';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, Check, Loader2, Clock, Server, Globe, Database, ExternalLink } from 'lucide-react';
import { usePipelineRun } from '@/hooks/usePipelineRun';

/** Mirror of mockDeployment.steps[i].status. */
type StepStatus = 'completed' | 'running' | 'failed' | 'pending';

/**
 * Coarse mapping from backend `stage` (LangGraph node name) to the
 * wizard's deployment timeline.  The mock timeline is preserved; each
 * mock step gets a derived status based on which backend stage is
 * currently in flight or has been passed.
 */
const STAGE_ORDER: string[] = [
  'human_approval',
  'iac_generator',          // already done by this step, but kept as anchor
  'observability',
  'finops',
  'done',
];

function deriveStepStatus(stepIndex: number, currentStage: string, runStatus: string): StepStatus {
  if (runStatus === 'failed') {
    return stepIndex === 0 ? 'failed' : 'pending';
  }
  if (runStatus === 'completed') return 'completed';
  const currentIdx = STAGE_ORDER.indexOf(currentStage);
  // Best-effort interleave the (mock) timeline indices onto the
  // backend's stage sequence — each mock step ~= one backend stage.
  const mockStageForIndex = STAGE_ORDER[Math.min(stepIndex, STAGE_ORDER.length - 1)];
  const mockIdx = STAGE_ORDER.indexOf(mockStageForIndex);
  if (currentIdx < 0) return stepIndex === 0 ? 'running' : 'pending';
  if (mockIdx < currentIdx) return 'completed';
  if (mockIdx === currentIdx) return 'running';
  return 'pending';
}

const PipelineStep7: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError } = usePipelineRun(runId);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // Derive every (mock) timeline step's status from the live run.
  const deploy = useMemo(() => {
    const stage = runData?.stage ?? 'queued';
    const status = runData?.status ?? 'pending';
    const steps = mockDeployment.steps.map((s, i) => ({
      ...s,
      status: deriveStepStatus(i, stage, status),
    }));
    return {
      ...mockDeployment,
      status: status === 'completed' ? 'completed' : 'in_progress',
      steps,
    };
  }, [runData]);
  const infra = deploy.deployedInfrastructure;

  if (!runId) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <AlertCircle className="w-10 h-10 text-orange-500 mx-auto" />
        <h1 className="text-xl font-semibold">No pipeline run selected</h1>
        <button
          onClick={() => navigate('/pipeline/start')}
          className="nephele-gradient-cta text-white px-6 py-2.5 rounded-full font-semibold"
        >
          Go to Step 1
        </button>
      </div>
    );
  }

  if (runError) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <AlertCircle className="w-10 h-10 text-red-500 mx-auto" />
        <p className="text-sm text-muted-foreground">{runError}</p>
      </div>
    );
  }

  if (runLoading && !runData) {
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
          {deploy.status === 'completed'
            ? 'Deployment successful!'
            : `Deploying infrastructure — pipeline stage: `}
          {deploy.status !== 'completed' && (
            <span className="font-mono">{runData?.stage || 'queued'}</span>
          )}
        </p>
        {runData?.error && (
          <p className="text-sm text-red-600 mt-2 flex items-center gap-1">
            <AlertCircle className="w-4 h-4" /> {runData.error}
          </p>
        )}
      </div>

      <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-2 text-xs text-orange-700">
        <strong>Note:</strong> The detailed per-step timeline (durations, individual resource counts) is awaiting backend
        support — the steps below derive their status from the live pipeline stage (<span className="font-mono">{runData?.stage}</span>).
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4">Deployment Timeline</h2>
        <div className="space-y-0">
          {deploy.steps.map((step, i) => (
            <div key={step.name} className="flex gap-4">
              <div className="flex flex-col items-center">
                <div className={`w-8 h-8 rounded-full flex items-center justify-center shrink-0 ${
                  step.status === 'completed' ? 'bg-accent/10 text-accent' :
                  step.status === 'running' ? 'bg-blue-50 text-blue-500' :
                  step.status === 'failed' ? 'bg-red-50 text-red-600' :
                  'bg-gray-100 text-muted-foreground'
                }`}>
                  {step.status === 'completed' ? <Check className="w-4 h-4" /> :
                   step.status === 'running' ? <Loader2 className="w-4 h-4 animate-spin" /> :
                   <Clock className="w-4 h-4" />}
                </div>
                {i < deploy.steps.length - 1 && <div className="w-px h-full min-h-[24px] bg-gray-200" />}
              </div>
              <div className="pb-6 flex-1">
                <div className="flex items-center justify-between">
                  <p className="text-sm font-medium text-foreground">{step.name}</p>
                  <span className="text-xs text-muted-foreground">{step.duration}s</span>
                </div>
                {step.resourceChanges && (
                  <p className="text-xs text-muted-foreground mt-1">
                    Creating: {step.resourceChanges.create} resources
                  </p>
                )}
                {step.servicesHealthy !== undefined && (
                  <p className="text-xs text-accent mt-1">
                    {step.servicesHealthy} services healthy, {step.failedServices} failed
                  </p>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>

      {deploy.status === 'completed' && infra && (
        <>
          <div className="nephele-card border-accent/20 bg-accent/5">
            <div className="flex items-center gap-3 mb-4">
              <div className="w-10 h-10 rounded-full bg-accent/10 flex items-center justify-center">
                <Check className="w-5 h-5 text-accent" />
              </div>
              <div>
                <h2 className="text-lg font-bold text-foreground">Deployment Successful</h2>
                <p className="text-xs text-muted-foreground">Completed at {new Date(deploy.completedAt!).toLocaleTimeString()}</p>
              </div>
            </div>

            <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
              <InfoItem icon={<Globe className="w-4 h-4" />} label="Cloud" value={`${infra.cloudProvider} ${infra.region}`} />
              <InfoItem icon={<Server className="w-4 h-4" />} label="Services" value={`${infra.services} running`} />
              <InfoItem icon={<Database className="w-4 h-4" />} label="Databases" value={String(infra.databases)} />
            </div>

            <div className="mt-4 p-3 rounded-lg bg-white/60">
              <p className="text-xs text-muted-foreground mb-1">Load Balancer</p>
              <p className="text-sm font-mono text-foreground">{infra.loadBalancer}</p>
            </div>
          </div>

          <div className="nephele-card">
            <h2 className="text-lg font-semibold text-foreground mb-4">Next Steps</h2>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <NextStepCard title="Observability" desc="Monitor your infrastructure health" onClick={() => { window.scrollTo(0, 0); navigate('/observability'); }} />
              <NextStepCard title="FinOps" desc="Track spending and optimize costs" onClick={() => { window.scrollTo(0, 0); navigate('/costs'); }} />
              <NextStepCard title="Dashboard" desc="View all pipeline runs" onClick={() => { window.scrollTo(0, 0); navigate('/dashboard'); }} />
              <NextStepCard title="Start New Pipeline" desc="Deploy another repository" onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/start'); }} />
            </div>
          </div>
        </>
      )}
    </div>
  );
};

const InfoItem: React.FC<{ icon: React.ReactNode; label: string; value: string }> = ({ icon, label, value }) => (
  <div className="flex items-center gap-2 p-3 rounded-lg bg-white/50">
    <div className="text-accent">{icon}</div>
    <div>
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="text-sm font-medium text-foreground">{value}</p>
    </div>
  </div>
);

const NextStepCard: React.FC<{ title: string; desc: string; onClick: () => void }> = ({ title, desc, onClick }) => (
  <button onClick={onClick} className="p-4 rounded-xl border border-gray-200 hover:border-accent/30 hover:bg-accent/5 text-left transition-all group">
    <p className="text-sm font-semibold text-foreground group-hover:text-accent transition-colors flex items-center gap-1">
      {title} <ExternalLink className="w-3 h-3 opacity-0 group-hover:opacity-100 transition-opacity" />
    </p>
    <p className="text-xs text-muted-foreground mt-1">{desc}</p>
  </button>
);

export default PipelineStep7;
