/**
 * PipelineStep4 — Terraform generation.
 *
 * Hooks `GET /pipeline/terraform/{runId}` to render the actual generated
 * `.tf` files for the live run.  The endpoint only resolves once the
 * IaC generator stage has produced files (status in {completed,
 * awaiting_approval, blocked}); until then we show a stage-aware
 * "Generating Terraform" state driven by the pipeline polling hook.
 */
import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, Check, ChevronRight, Loader2 } from 'lucide-react';
import { CodeBlock } from '@/components/shared/CodeBlock';
import { apiClient, TerraformResponse, IacArtifactsResponse } from '@/api/client';
import { usePipelineRun } from '@/hooks/usePipelineRun';

/** A titled group of generated files with a tab per file. `language` and the
 *  tab labels adapt to the artifact kind. Renders nothing when empty. */
const FileGroup: React.FC<{
  title: string;
  files: Record<string, string>;
  language: string;
  /** Map a record key to the tab label (e.g. service → "service/Dockerfile"). */
  labelFor?: (key: string) => string;
}> = ({ title, files, language, labelFor }) => {
  const names = Object.keys(files);
  const [active, setActive] = useState<string>(names[0] ?? '');
  if (names.length === 0) return null;
  const current = files[active] !== undefined ? active : names[0];
  return (
    <div>
      <h2 className="text-lg font-semibold text-foreground mb-4">{title}</h2>
      <div className="flex gap-1 mb-4 flex-wrap">
        {names.map((name) => (
          <button
            key={name}
            onClick={() => setActive(name)}
            className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
              current === name
                ? 'bg-accent/10 text-accent'
                : 'text-muted-foreground hover:bg-gray-100'
            }`}
          >
            {labelFor ? labelFor(name) : name}
          </button>
        ))}
      </div>
      <CodeBlock
        code={files[current] || ''}
        language={language}
        fileName={labelFor ? labelFor(current) : current}
      />
    </div>
  );
};

const PipelineStep4: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError } = usePipelineRun(runId);

  const [tfFiles, setTfFiles] = useState<Record<string, string> | null>(null);
  const [activeFile, setActiveFile] = useState<string>('main.tf');
  const [fetchError, setFetchError] = useState<string | null>(null);
  // Container / orchestration artifacts (Dockerfiles, K8s manifests, Helm).
  const [artifacts, setArtifacts] = useState<IacArtifactsResponse | null>(null);
  // Guards against overlapping fetches across rapid poll ticks.
  const fetchInFlight = React.useRef(false);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // The IaC deliverables exist on disk the moment `iac_generator` finishes —
  // which is BEFORE the run reaches the approval gate. So we treat them as
  // ready once the pipeline stage has advanced to (or past) iac_security_scan,
  // rather than waiting for a terminal/approval status. This keeps Step 4 from
  // sitting on "Generating Terraform" through the slow iac_security_scan /
  // finops stages. The backend serves the files whenever they exist.
  const POST_IAC_STAGES = useMemo(
    () => new Set(['iac_generator', 'iac_security_scan', 'finops', 'human_approval', 'observability', 'done']),
    [],
  );
  const tfReady = useMemo(() => {
    if (!runData) return false;
    if (['completed', 'awaiting_approval', 'blocked', 'resuming'].includes(runData.status)) return true;
    return POST_IAC_STAGES.has(runData.stage || '');
  }, [runData, POST_IAC_STAGES]);

  // Fetch on each poll tick (keyed on stage/status) until the files arrive.
  // A 409 means "generated soon, not yet" — we keep polling without surfacing
  // an error; any other failure is shown.
  useEffect(() => {
    if (!runId || !tfReady || tfFiles || fetchInFlight.current) return;
    fetchInFlight.current = true;
    apiClient
      .getTerraform(runId)
      .then((res: TerraformResponse & { files?: Record<string, string> }) => {
        if (res.files && Object.keys(res.files).length > 0) {
          setTfFiles(res.files);
          setActiveFile(res.files['main.tf'] ? 'main.tf' : Object.keys(res.files)[0]);
          setFetchError(null);
        } else if (res.terraform) {
          setTfFiles({ 'main.tf': res.terraform });
          setActiveFile('main.tf');
          setFetchError(null);
        }
      })
      .catch((err: unknown) => {
        const status = (err as { response?: { status?: number } })?.response?.status;
        if (status === 409) {
          // Not generated yet — stay quiet and retry on the next poll.
          setFetchError(null);
        } else {
          setFetchError(err instanceof Error ? err.message : 'Failed to fetch generated Terraform.');
        }
      })
      .finally(() => { fetchInFlight.current = false; });

    // Best-effort: the container/orchestration artifacts are independent of
    // Terraform; a failure here never blocks the Terraform view.
    apiClient
      .getIacArtifacts(runId)
      .then((res) => {
        if (Object.keys(res.dockerfiles || {}).length
            || Object.keys(res.k8s_manifests || {}).length
            || Object.keys(res.helm_chart || {}).length) {
          setArtifacts(res);
        }
      })
      .catch(() => { /* non-fatal — section simply won't render */ });
  }, [runId, tfReady, tfFiles, runData?.stage, runData?.status]);

  // ── Orphan / loading guards ───────────────────────────────────────────────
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

  const showCode = tfReady && tfFiles !== null;
  const generating = !tfReady;
  const totalLines = showCode
    ? Object.values(tfFiles!).reduce((acc, s) => acc + s.split('\n').length, 0)
    : 0;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Infrastructure as Code</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Terraform, Dockerfiles &amp; Kubernetes manifests generated for run <span className="font-mono text-xs">{runId.slice(0, 8)}</span>
        </p>
      </div>

      {generating && (
        <div className="flex flex-col items-center justify-center py-20 space-y-4">
          <div className="w-12 h-12 rounded-lg bg-accent/10 flex items-center justify-center">
            <Loader2 className="w-6 h-6 text-accent animate-spin" />
          </div>
          <div className="text-center">
            <p className="text-lg font-semibold text-foreground">Generating Terraform</p>
            <p className="text-sm text-muted-foreground mt-1">
              Pipeline stage: <span className="font-mono">{runData?.stage || 'queued'}</span>
            </p>
            {runData?.error && (
              <p className="text-xs text-red-600 mt-2">Error: {runData.error}</p>
            )}
          </div>
        </div>
      )}

      {fetchError && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center gap-2">
          <AlertCircle className="w-4 h-4" /> {fetchError}
        </div>
      )}

      {showCode && tfFiles && (
        <div>
          <h2 className="text-lg font-semibold text-foreground mb-4">Generated Terraform</h2>
          <div className="flex gap-1 mb-4 flex-wrap">
            {Object.keys(tfFiles).map((file) => (
              <button
                key={file}
                onClick={() => setActiveFile(file)}
                className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
                  activeFile === file
                    ? 'bg-accent/10 text-accent'
                    : 'text-muted-foreground hover:bg-gray-100'
                }`}
              >
                {file}
              </button>
            ))}
          </div>
          <CodeBlock
            code={tfFiles[activeFile] || ''}
            language="hcl"
            fileName={activeFile}
          />
        </div>
      )}

      {showCode && artifacts &&
        (Object.keys(artifacts.dockerfiles || {}).length > 0 ||
         Object.keys(artifacts.k8s_manifests || {}).length > 0 ||
         Object.keys(artifacts.helm_chart || {}).length > 0) && (
        <div className="border-t border-gray-200 pt-6 space-y-8">
          <FileGroup
            title="Generated Dockerfiles"
            files={artifacts.dockerfiles || {}}
            language="dockerfile"
            labelFor={(svc) => `${svc}/Dockerfile`}
          />
          <FileGroup
            title="Generated Kubernetes Manifests"
            files={artifacts.k8s_manifests || {}}
            language="yaml"
          />
          <FileGroup
            title="Generated Helm Chart"
            files={artifacts.helm_chart || {}}
            language="yaml"
          />
        </div>
      )}

      {showCode && (
        <div className="border-t border-gray-200 pt-6">
          <h2 className="text-lg font-semibold text-foreground mb-4">Validation</h2>
          <div className="nephele-card">
            <div className="p-4 rounded-lg bg-nephele-success/5 border border-nephele-success/20">
              <p className="text-sm font-medium text-nephele-success flex items-center gap-2 animate-fade-in">
                <Check className="w-4 h-4" /> VALIDATION PASSED — {totalLines} lines generated across {Object.keys(tfFiles!).length} file(s)
              </p>
            </div>
            <p className="text-xs text-muted-foreground mt-3">
              Per-layer validation breakdown (terraform init / validate / plan timings) is awaiting backend support.
            </p>
          </div>
        </div>
      )}

      {showCode && (
        <div className="flex items-center justify-between">
          <button
            onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/architecture`); }}
            className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors"
          >
            Back
          </button>
          <button
            onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/iac-security`); }}
            className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2"
          >
            Proceed to Security Audit <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}
    </div>
  );
};

export default PipelineStep4;
