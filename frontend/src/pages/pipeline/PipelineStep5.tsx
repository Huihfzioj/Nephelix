/**
 * PipelineStep5 — IaC security & compliance audit results.
 *
 * Renders the REAL `iac_audit_report` from the pipeline run (the
 * iac_security_scan / security_compliance node — Checkov + Trivy + OPA),
 * mirroring Step 2's read-only findings view. Fixable IaC findings are
 * handled by the backend's regeneration loop, so this view is informational:
 * it shows what was found and whether compliance passed.
 */
import { useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, AlertTriangle, CheckCircle2, ChevronRight, Loader2, Shield } from 'lucide-react';
import {
  FindingsSection,
  StatCard,
  withKeys,
  type ScanFinding,
} from '@/components/shared/SecurityFindings';
import { usePipelineRun } from '@/hooks/usePipelineRun';

const PipelineStep5: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError } = usePipelineRun(runId);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  const audit = runData?.iac_audit_report ?? null;
  const allFindings: ScanFinding[] = audit
    ? withKeys([...(audit.fixable_findings || []), ...(audit.unfixable_findings || [])])
    : [];
  const fixable = allFindings.filter((f) => f.fixable);
  const unfixable = allFindings.filter((f) => !f.fixable);
  const critical = audit?.critical_count ?? allFindings.filter((f) => f.severity === 'CRITICAL').length;
  const high = audit?.high_count ?? allFindings.filter((f) => f.severity === 'HIGH').length;

  const ready = Boolean(audit);
  const failed = runData?.status === 'failed' || runData?.status === 'blocked';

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
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">IaC Security &amp; Compliance</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Infrastructure audit (Checkov · Trivy · OPA) on the generated Terraform
        </p>
      </div>

      {failed && (
        <div className="nephele-card border-red-200 bg-red-50 flex items-start gap-3">
          <AlertCircle className="w-5 h-5 text-red-600 flex-shrink-0 mt-0.5" />
          <div>
            <p className="text-sm font-medium text-red-700">Pipeline {runData?.status}</p>
            <p className="text-xs text-red-600 mt-0.5">{runData?.error || 'Unknown error.'}</p>
          </div>
        </div>
      )}

      {!ready && !failed && (
        <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700 flex items-start gap-2">
          <AlertCircle className="w-4 h-4 mt-0.5" />
          <span>
            <strong>Awaiting IaC audit.</strong> This step runs after Terraform generation —
            current stage is <span className="font-mono">{runData?.stage || 'queued'}</span>.
            Results appear once <span className="font-mono">iac_security_scan</span> finishes.
          </span>
        </div>
      )}

      {ready && audit && (
        <>
          {(audit.scanner_warnings?.length ?? 0) > 0 && (
            <div className="nephele-card border-orange-200 bg-orange-50/60 flex items-start gap-2 text-sm text-orange-700">
              <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" />
              <div>
                <p className="font-medium">A scanner didn&apos;t complete cleanly — results may be incomplete.</p>
                <ul className="list-disc list-inside text-xs mt-1">
                  {audit.scanner_warnings!.map((w, i) => <li key={i}>{w}</li>)}
                </ul>
              </div>
            </div>
          )}

          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <StatCard label="Critical" value={String(critical)} color="text-red-600" />
            <StatCard label="High" value={String(high)} color="text-orange-500" />
            <StatCard label="Fixable" value={String(fixable.length)} color="text-accent" />
            <StatCard label="Unfixable" value={String(unfixable.length)} color="text-muted-foreground" />
          </div>

          <div className={`nephele-card flex items-center gap-3 ${
            audit.compliance_passed ? 'border-accent/30 bg-accent/5' : 'border-orange-200 bg-orange-50'
          }`}>
            {audit.compliance_passed
              ? <CheckCircle2 className="w-5 h-5 text-accent" />
              : <AlertTriangle className="w-5 h-5 text-orange-500" />}
            <p className="text-sm font-medium text-foreground">
              {audit.compliance_passed
                ? 'Compliance passed — no unfixable high/critical findings in the generated IaC.'
                : 'Compliance failed — unfixable high/critical findings in the generated IaC.'}
            </p>
          </div>

          {allFindings.length === 0 ? (
            <div className="nephele-card text-center py-10">
              <Shield className="w-10 h-10 mx-auto mb-2 text-accent" />
              <p className="text-sm font-medium text-foreground">No issues found</p>
              <p className="text-xs text-muted-foreground mt-1">The generated infrastructure came back clean.</p>
            </div>
          ) : (
            <>
              <FindingsSection
                title="Unfixable Compliance Gaps"
                kind="unfixable"
                findings={unfixable}
                expandedId={expandedId}
                setExpandedId={setExpandedId}
              />
              <FindingsSection
                title="Fixable Findings (auto-remediated by regeneration)"
                kind="fixable"
                findings={fixable}
                expandedId={expandedId}
                setExpandedId={setExpandedId}
              />
            </>
          )}
        </>
      )}

      <div className="flex items-center justify-between">
        <button
          onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/terraform`); }}
          className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors"
        >
          Back
        </button>
        <button
          onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/approval`); }}
          className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2"
        >
          Proceed to Approval <ChevronRight className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};

export default PipelineStep5;
