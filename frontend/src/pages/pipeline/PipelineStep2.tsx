/**
 * PipelineStep2 — Source-code security scan results.
 *
 * IMPORTANT design: this step does NOT fire its own scan.  The pipeline
 * graph kicked off in Step 1 already runs `source_security_scan` as one
 * of its nodes; this view simply polls the pipeline run and renders the
 * findings the moment that node finishes (via `source_audit_report` on
 * the /status payload).
 *
 * Approve / decline / commit-to-GitHub still works exactly like the
 * standalone /audit page — it operates on the findings array, not on
 * the scan endpoint.
 */
import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  ChevronRight,
  Loader2,
  Shield,
} from 'lucide-react';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import {
  FindingsSection,
  StatCard,
  CommitToGitHubCard,
  withKeys,
  type ScanFinding,
  type FindingAction,
} from '@/components/shared/SecurityFindings';
import type { FixToCommit } from '@/api/client';
import { usePipelineRun } from '@/hooks/usePipelineRun';

const PipelineStep2: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError } = usePipelineRun(runId);

  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [actions, setActions] = useState<Record<string, FindingAction>>({});

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // ── Adapt pipeline findings to the shared FindingsSection shape ──────────
  const audit = runData?.source_audit_report ?? null;
  const allFindings: ScanFinding[] = useMemo(() => {
    if (!audit) return [];
    return withKeys([
      ...(audit.fixable_findings || []),
      ...(audit.unfixable_findings || []),
    ]);
  }, [audit]);

  const fixable = useMemo(() => allFindings.filter((f) => f.fixable), [allFindings]);
  const unfixable = useMemo(() => allFindings.filter((f) => !f.fixable), [allFindings]);
  const critical = audit?.critical_count ?? allFindings.filter((f) => f.severity === 'CRITICAL').length;
  const high     = audit?.high_count     ?? allFindings.filter((f) => f.severity === 'HIGH').length;
  const approvedCount = fixable.filter((f) => actions[f.__key] === 'approved').length;
  const declinedCount = fixable.filter((f) => actions[f.__key] === 'declined').length;
  const acknowledgedCount = unfixable.filter((f) => actions[f.__key] === 'acknowledged').length;

  const approvedFixes = useMemo<FixToCommit[]>(
    () => fixable
      .filter((f) => actions[f.__key] === 'approved' && f.proposed_fix)
      .map((f) => ({
        file: f.file,
        before: f.proposed_fix!.before,
        after: f.proposed_fix!.after,
      })),
    [fixable, actions],
  );

  const setAction = (key: string, action: FindingAction) =>
    setActions((prev) => ({ ...prev, [key]: action }));

  // ── Derived render state ─────────────────────────────────────────────────
  // The wizard's three real states for this step:
  //   1. waiting   — pipeline hasn't finished source_security_scan yet
  //   2. failed    — the pipeline failed (don't try to render partial data)
  //   3. ready     — findings are available
  const ready = Boolean(audit);
  const failed = runData?.status === 'failed';

  // ── Orphan / loading guards ──────────────────────────────────────────────
  if (!runId) {
    return (
      <div className="max-w-2xl mx-auto py-20 text-center space-y-4">
        <AlertCircle className="w-10 h-10 text-orange-500 mx-auto" />
        <h1 className="text-xl font-semibold">No pipeline run selected</h1>
        <p className="text-sm text-muted-foreground">
          You opened this step without a live run.  Start a new pipeline from Step 1.
        </p>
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
        <h1 className="text-xl font-semibold">Could not load pipeline run</h1>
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
        <h1 className="text-2xl font-bold text-foreground">Source Code Analysis</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Findings from the pipeline's source-code security scan
          {runData?.repo_url && (
            <> on <span className="font-mono text-xs">{runData.repo_url}</span></>
          )}
        </p>
      </div>

      {failed && (
        <div className="nephele-card border-red-200 bg-red-50 flex items-start gap-3">
          <AlertCircle className="w-5 h-5 text-red-600 flex-shrink-0 mt-0.5" />
          <div>
            <p className="text-sm font-medium text-red-700">Pipeline failed</p>
            <p className="text-xs text-red-600 mt-0.5">{runData?.error || 'Unknown error.'}</p>
          </div>
        </div>
      )}

      {!ready && !failed && (() => {
        // Stages BEFORE source_security_scan in the pipeline graph.
        // Anything else means the scan should have run already.
        const preScan = new Set([
          'queued', 'setup_sandbox', 'code_intelligence',
        ]);
        const currentStage = runData?.stage || 'queued';
        const scanShouldHaveRun = !preScan.has(currentStage);

        if (scanShouldHaveRun) {
          // Pipeline already moved past source_security_scan but the
          // findings never landed.  Either the scan failed silently or
          // hit a sandbox issue.  Tell the user to check the API logs.
          return (
            <div className="nephele-card border-orange-200 bg-orange-50 flex items-start gap-3">
              <AlertCircle className="w-5 h-5 text-orange-600 flex-shrink-0 mt-0.5" />
              <div>
                <p className="text-sm font-medium text-orange-700">
                  Pipeline moved past <span className="font-mono">source_security_scan</span> without producing findings
                </p>
                <p className="text-xs text-orange-700 mt-1">
                  Current stage: <span className="font-mono">{currentStage}</span>.
                  The scan either failed silently or its node returned no
                  <span className="font-mono"> source_security_report</span>.
                  Check the API logs for <span className="font-mono">[source_security_scan]</span> error lines
                  (run id <span className="font-mono">{runId.slice(0, 8)}</span>).
                </p>
              </div>
            </div>
          );
        }

        return (
          <SandboxAnimation
            phase="running"
            message={`Pipeline running — currently in stage: ${currentStage}. Source scan results will appear here once source_security_scan finishes.`}
          />
        );
      })()}

      {ready && (
        <>
          {/* ── Scanner warnings (incomplete scan banner) ───────────────
              Surfaces when trivy / semgrep ran but didn't complete
              cleanly (DB missing, ruleset failed to load, sandbox script
              crashed, etc.).  Without this a "0 findings" result silently
              looks identical to "clean repo." */}
          {audit?.scanner_warnings && audit.scanner_warnings.length > 0 && (
            <div className="nephele-card border-orange-300 bg-orange-50">
              <div className="flex items-start gap-3">
                <AlertTriangle className="w-5 h-5 text-orange-600 flex-shrink-0 mt-0.5" />
                <div className="space-y-2">
                  <p className="text-sm font-semibold text-orange-800">
                    Scan completed with {audit.scanner_warnings.length} warning
                    {audit.scanner_warnings.length === 1 ? '' : 's'} — findings shown may be incomplete
                  </p>
                  <ul className="text-xs text-orange-700 list-disc list-inside space-y-1">
                    {audit.scanner_warnings.map((w, i) => (
                      <li key={i} className="font-mono">{w}</li>
                    ))}
                  </ul>
                  <p className="text-xs text-orange-700">
                    Treat the counts below as a lower bound; rerun once the underlying scanner issue is
                    resolved (check the API logs for <span className="font-mono">[trivy]</span> /
                    <span className="font-mono"> [semgrep]</span> error lines).
                  </p>
                </div>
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
            audit?.compliance_passed ? 'border-accent/30 bg-accent/5' : 'border-orange-200 bg-orange-50'
          }`}>
            {audit?.compliance_passed
              ? <CheckCircle2 className="w-5 h-5 text-accent" />
              : <AlertTriangle className="w-5 h-5 text-orange-500" />}
            <p className="text-sm font-medium text-foreground">
              {audit?.compliance_passed
                ? 'Compliance passed — no unfixable high/critical findings.'
                : 'Compliance failed — unfixable high/critical findings present.'}
            </p>
          </div>

          {allFindings.length === 0 ? (
            <div className={`nephele-card text-center py-10 ${
              audit?.scanner_warnings?.length ? 'border-orange-200 bg-orange-50/40' : ''
            }`}>
              <Shield className={`w-10 h-10 mx-auto mb-2 ${
                audit?.scanner_warnings?.length ? 'text-orange-500' : 'text-accent'
              }`} />
              {audit?.scanner_warnings?.length ? (
                <>
                  <p className="text-sm font-medium text-foreground">No findings reported</p>
                  <p className="text-xs text-muted-foreground mt-1">
                    The scanners flagged warnings (see banner above) — treat this as <em>"unknown"</em>,
                    not <em>"clean"</em>.
                  </p>
                </>
              ) : (
                <>
                  <p className="text-sm font-medium text-foreground">No vulnerabilities found</p>
                  <p className="text-xs text-muted-foreground mt-1">This repository came back clean.</p>
                </>
              )}
            </div>
          ) : (
            <>
              <FindingsSection
                title="Unfixable Vulnerabilities"
                kind="unfixable"
                findings={unfixable}
                expandedId={expandedId}
                setExpandedId={setExpandedId}
                actionState={actions}
                onAcknowledge={(key) => setAction(key, 'acknowledged')}
              />
              <FindingsSection
                title="Fixable Vulnerabilities"
                kind="fixable"
                findings={fixable}
                expandedId={expandedId}
                setExpandedId={setExpandedId}
                actionState={actions}
                onApprove={(key) => setAction(key, 'approved')}
                onDecline={(key) => setAction(key, 'declined')}
              />

              <CommitToGitHubCard fixes={approvedFixes} />

              <div className="nephele-card bg-gray-50">
                <h3 className="font-semibold text-foreground mb-2">Summary</h3>
                <div className="grid grid-cols-2 gap-2 text-sm">
                  <p className="text-muted-foreground">Fixable: <span className="text-foreground font-medium">{fixable.length}</span></p>
                  <p className="text-muted-foreground">Approved: <span className="text-accent font-medium">{approvedCount}</span></p>
                  <p className="text-muted-foreground">Declined: <span className="text-destructive font-medium">{declinedCount}</span></p>
                  <p className="text-muted-foreground">Unfixable Acknowledged: <span className="text-foreground font-medium">{acknowledgedCount}/{unfixable.length}</span></p>
                </div>
              </div>
            </>
          )}
        </>
      )}

      {(() => {
        // "Proceed to Architecture" is gated on the pipeline actually
        // having proposed_architecture available — i.e. the backend has
        // already run architecture_proposer and (typically) paused at the
        // architecture-approval gate.  Until then there's nothing for Step 3
        // to render, so we keep the button disabled with a clear label.
        const archReady = Boolean(runData?.proposed_architecture)
          || runData?.status === 'awaiting_architecture_approval';
        const stage = runData?.stage || 'queued';
        return (
          <div className="flex items-center justify-between">
            <button
              onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/start'); }}
              className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors"
            >
              Back
            </button>
            <button
              onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/architecture`); }}
              disabled={!archReady}
              className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
              title={
                archReady
                  ? 'Continue to the architecture review'
                  : `Waiting for architecture_proposer (current stage: ${stage})`
              }
            >
              {archReady
                ? <>Proceed to Architecture <ChevronRight className="w-4 h-4" /></>
                : <><Loader2 className="w-4 h-4 animate-spin" /> Waiting for architecture…</>
              }
            </button>
          </div>
        );
      })()}
    </div>
  );
};

export default PipelineStep2;
