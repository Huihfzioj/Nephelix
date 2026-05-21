import React, { useState, useEffect, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronRight } from 'lucide-react';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import {
  FindingsSection,
  StatCard,
  CommitToGitHubCard,
  withKeys,
  type ScanFinding,
  type FindingAction,
} from '@/components/shared/SecurityFindings';
import { mockVulnerabilityFindings } from '@/data/mockData';
import type {
  VulnerabilityFindings,
  FixableVulnerability,
  UnfixableVulnerability,
} from '@/types/pipeline-ui';
import type { SecurityScanFinding, FixToCommit } from '@/api/client';

// ── Adapters ───────────────────────────────────────────────────────────────────
// The pipeline's mock findings use the legacy VulnerabilityFindings shape;
// map them to the canonical SecurityScanFinding the shared UI renders. When
// the orchestrator fills this step for real, it already produces the
// canonical shape — these adapters then simply fall away.

const adaptFixable = (v: FixableVulnerability): SecurityScanFinding => ({
  tool: v.tool,
  type: v.type,
  rule_id: v.id,
  severity: v.severity,
  title: v.title,
  message: v.issue || v.riskAssessment || '',
  file: v.autoFix?.file || v.location || '',
  line: 0,
  resource: v.package || '',
  version: v.currentVersion || '',
  fixed_version: v.recommendedVersion || '',
  code: v.autoFix?.before || '',
  fixable: true,
  fix_type: v.package ? 'dependency_upgrade' : 'code_change',
  fix_difficulty: '',
  requires_human_intervention: false,
  fix_guidance: v.autoFix?.reasoning || v.riskAssessment || '',
  proposed_fix: v.autoFix
    ? { before: v.autoFix.before, after: v.autoFix.after, reasoning: v.autoFix.reasoning }
    : undefined,
});

const adaptUnfixable = (v: UnfixableVulnerability): SecurityScanFinding => ({
  tool: v.tool,
  type: v.type,
  rule_id: v.id,
  severity: v.severity,
  title: v.title,
  message: v.description || '',
  file: '',
  line: 0,
  resource: '',
  version: '',
  fixed_version: '',
  code: '',
  fixable: false,
  fix_type: 'upstream_patch',
  fix_difficulty: '',
  requires_human_intervention: true,
  fix_guidance: v.rootCause || v.solutions?.[0]?.title || '',
});

const PipelineStep2: React.FC = () => {
  const navigate = useNavigate();

  // Adapt the (mock) pipeline findings into the canonical shape once.
  const scanFindings = useMemo<ScanFinding[]>(() => {
    const vf = mockVulnerabilityFindings as VulnerabilityFindings;
    return withKeys([
      ...vf.fixable.map(adaptFixable),
      ...vf.unfixable.map(adaptUnfixable),
    ]);
  }, []);

  const [actions, setActions] = useState<Record<string, FindingAction>>({});
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [showSandbox, setShowSandbox] = useState(true);
  const [sandboxPhase, setSandboxPhase] =
    useState<'creating' | 'running' | 'destroying' | 'complete'>('creating');

  useEffect(() => { window.scrollTo(0, 0); }, []);

  useEffect(() => {
    const timers = [
      setTimeout(() => setSandboxPhase('running'), 1500),
      setTimeout(() => setSandboxPhase('complete'), 2500),
      setTimeout(() => setShowSandbox(false), 3500),
    ];
    return () => timers.forEach(clearTimeout);
  }, []);

  const fixable = useMemo(() => scanFindings.filter((f) => f.fixable), [scanFindings]);
  const unfixable = useMemo(() => scanFindings.filter((f) => !f.fixable), [scanFindings]);

  const critical = scanFindings.filter((f) => f.severity === 'CRITICAL').length;
  const high = scanFindings.filter((f) => f.severity === 'HIGH').length;
  const approvedCount = fixable.filter((f) => actions[f.__key] === 'approved').length;
  const declinedCount = fixable.filter((f) => actions[f.__key] === 'declined').length;
  const acknowledgedCount = unfixable.filter((f) => actions[f.__key] === 'acknowledged').length;

  // Approved findings carrying a real proposed code change.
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

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Source Code Analysis</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Security vulnerabilities detected in your codebase
        </p>
      </div>

      {showSandbox && (
        <SandboxAnimation phase={sandboxPhase} message="Scanning codebase for security vulnerabilities..." />
      )}

      {!showSandbox && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <StatCard label="Critical" value={String(critical)} color="text-red-600" />
            <StatCard label="High" value={String(high)} color="text-orange-500" />
            <StatCard label="Fixable" value={String(fixable.length)} color="text-accent" />
            <StatCard label="Unfixable" value={String(unfixable.length)} color="text-muted-foreground" />
          </div>

          {/* Unfixable first — they need attention and cannot be auto-remediated. */}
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

          <div className="flex items-center justify-between">
            <button
              onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/start'); }}
              className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors"
            >
              Back
            </button>
            <button
              onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/architecture'); }}
              className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2"
            >
              Proceed to Architecture <ChevronRight className="w-4 h-4" />
            </button>
          </div>
        </>
      )}
    </div>
  );
};

export default PipelineStep2;
