import React, { useState, useEffect, useMemo } from 'react';
import {
  Shield,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  ChevronLeft,
  ChevronRight,
  Filter,
  Check,
  X,
  GitBranch,
  Loader2,
  ExternalLink,
  CheckCircle2,
} from 'lucide-react';
import { CodeBlock } from './CodeBlock';
import type {
  SecurityScanFinding,
  FixToCommit,
  CommitFixesResponse,
} from '@/api/client';

// Shared security-findings UI — used by both the Security Analysis page
// (read-only) and the pipeline's Source Code Analysis step. Fixable findings
// are interactive (Approve / Decline via the action props); unfixable findings
// are informational only — the continue/block decision is made at the security
// gate, not per finding.

// A finding plus a stable per-render key (filtering/sorting/paging shuffle
// order, so React keys and the expanded-row id must not depend on position).
export type ScanFinding = SecurityScanFinding & { __key: string };
export type FindingAction = 'pending' | 'approved' | 'declined' | 'acknowledged';

const SEVERITY_RANK: Record<string, number> = {
  CRITICAL: 4, HIGH: 3, MEDIUM: 2, LOW: 1, UNKNOWN: 0,
};
const SEVERITY_ORDER = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN'];
const PAGE_SIZE = 8;

const severityColor: Record<string, string> = {
  CRITICAL: 'bg-red-100 text-red-700 border-red-200',
  HIGH:     'bg-orange-100 text-orange-600 border-orange-200',
  MEDIUM:   'bg-yellow-100 text-yellow-600 border-yellow-200',
  LOW:      'bg-blue-100 text-blue-600 border-blue-200',
  UNKNOWN:  'bg-gray-100 text-gray-600 border-gray-200',
};

const EXT_LANG: Record<string, string> = {
  js: 'javascript', jsx: 'jsx', ts: 'typescript', tsx: 'tsx',
  py: 'python', go: 'go', java: 'java', rb: 'ruby', php: 'php',
  cs: 'csharp', yaml: 'yaml', yml: 'yaml', tf: 'hcl', json: 'json',
};

const langForFile = (file: string): string => {
  const ext = (file.split('.').pop() || '').toLowerCase();
  return EXT_LANG[ext] || 'text';
};

/** Attach a stable per-render key to each finding. */
export const withKeys = (arr: SecurityScanFinding[]): ScanFinding[] =>
  arr.map((f, i) => ({ ...f, __key: `f${i}` }));

// ── Stat card ──────────────────────────────────────────────────────────────────

export const StatCard: React.FC<{ label: string; value: string; color: string }> = ({
  label, value, color,
}) => (
  <div className="nephele-card p-4 text-center">
    <p className={`text-2xl font-bold ${color}`}>{value}</p>
    <p className="text-xs text-muted-foreground mt-1">{label}</p>
  </div>
);

// ── Commit-to-GitHub card ──────────────────────────────────────────────────────
// Pass `onCommit` to make it functional (it calls the API and renders the
// result). Without `onCommit` it stays an inert placeholder.

export const CommitToGitHubCard: React.FC<{
  fixes: FixToCommit[];
  branch?: string;
  onCommit?: (fixes: FixToCommit[]) => Promise<CommitFixesResponse>;
}> = ({ fixes, branch = 'nephelix/security-fixes', onCommit }) => {
  const [phase, setPhase] = useState<'idle' | 'committing' | 'done' | 'error'>('idle');
  const [result, setResult] = useState<CommitFixesResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [checked, setChecked] = useState(false);   // placeholder mode only

  if (fixes.length === 0) return null;
  const n = fixes.length;
  const plural = n !== 1 ? 'es' : '';

  const doCommit = async () => {
    if (!onCommit) return;
    setPhase('committing');
    setError(null);
    try {
      const res = await onCommit(fixes);
      setResult(res);
      setPhase('done');
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || 'Commit failed — check the API logs.');
      setPhase('error');
    }
  };

  return (
    <div className="nephele-card">
      <h2 className="text-lg font-semibold text-foreground mb-3 flex items-center gap-2">
        <GitBranch className="w-5 h-5 text-accent" /> Commit Changes to GitHub
      </h2>

      {phase === 'done' && result ? (
        <div className="space-y-2">
          <p className="text-sm font-medium text-accent flex items-center gap-1">
            <CheckCircle2 className="w-4 h-4" />
            Committed {result.applied.length} file{result.applied.length !== 1 ? 's' : ''} to branch {result.branch}
          </p>
          {result.pr_url && (
            <a
              href={result.pr_url}
              target="_blank"
              rel="noreferrer"
              className="text-sm text-accent hover:underline inline-flex items-center gap-1"
            >
              View pull request <ExternalLink className="w-3.5 h-3.5" />
            </a>
          )}
          {result.skipped.length > 0 && (
            <div className="text-xs text-muted-foreground">
              <p className="font-medium">
                {result.skipped.length} fix{result.skipped.length !== 1 ? 'es' : ''} skipped:
              </p>
              <ul className="list-disc list-inside">
                {result.skipped.map((s, i) => (
                  <li key={i}>
                    <span className="text-foreground">{s.file || '(unknown file)'}</span> — {s.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      ) : (
        <>
          <p className="text-sm text-muted-foreground mb-3">
            {n} fix{plural} ready to commit to branch{' '}
            <span className="font-medium text-foreground">{branch}</span>
          </p>
          {onCommit ? (
            <button
              onClick={doCommit}
              disabled={phase === 'committing'}
              className="nephele-gradient-cta text-white px-5 py-2.5 rounded-lg text-sm
                font-semibold shadow-lg hover:brightness-110 transition-all flex items-center
                gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {phase === 'committing'
                ? <><Loader2 className="w-4 h-4 animate-spin" /> Committing…</>
                : <><GitBranch className="w-4 h-4" /> Commit {n} fix{plural} to GitHub</>}
            </button>
          ) : (
            <button
              onClick={() => setChecked(!checked)}
              className={`flex items-center gap-2 px-4 py-2.5 rounded-lg text-sm font-medium transition-all ${
                checked
                  ? 'bg-accent/10 text-accent border border-accent/30'
                  : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
              }`}
            >
              <div className={`w-4 h-4 rounded border flex items-center justify-center ${
                checked ? 'bg-accent border-accent' : 'border-gray-400'
              }`}>
                {checked && <Check className="w-3 h-3 text-white" />}
              </div>
              Commit fixes to branch {branch}
            </button>
          )}
          {phase === 'error' && (
            <p className="text-xs text-red-600 mt-2">{error}</p>
          )}
        </>
      )}
    </div>
  );
};

// ── Findings section: filters + severity sort + paging ─────────────────────────

export const FindingsSection: React.FC<{
  title: string;
  kind: 'fixable' | 'unfixable';
  findings: ScanFinding[];
  expandedId: string | null;
  setExpandedId: (id: string | null) => void;
  // Optional interactive workflow — when provided, cards show action buttons.
  actionState?: Record<string, FindingAction>;
  onApprove?: (key: string) => void;
  onDecline?: (key: string) => void;
}> = ({
  title, kind, findings, expandedId, setExpandedId,
  actionState, onApprove, onDecline,
}) => {
  const [tool, setTool] = useState('');
  const [severity, setSeverity] = useState('');
  const [page, setPage] = useState(0);

  // Filter options reflect only what this section actually contains.
  const tools = useMemo(
    () => Array.from(new Set(findings.map((f) => f.tool))).sort(),
    [findings],
  );
  const severities = useMemo(
    () => SEVERITY_ORDER.filter((s) => findings.some((f) => f.severity === s)),
    [findings],
  );

  // Only findings with an actual proposed code change can be approved and
  // committed — a Trivy CVE has no code diff to review.
  const approvable = useMemo(
    () => findings.filter((f) => f.proposed_fix),
    [findings],
  );

  // Apply filters, then order by descending severity.
  const visible = useMemo(() => {
    return findings
      .filter((f) => (!tool || f.tool === tool) && (!severity || f.severity === severity))
      .sort((a, b) => (SEVERITY_RANK[b.severity] ?? 0) - (SEVERITY_RANK[a.severity] ?? 0));
  }, [findings, tool, severity]);

  // A filter change invalidates the current page.
  useEffect(() => { setPage(0); }, [tool, severity]);

  const pageCount = Math.max(1, Math.ceil(visible.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount - 1);
  const pageItems = visible.slice(safePage * PAGE_SIZE, safePage * PAGE_SIZE + PAGE_SIZE);

  if (findings.length === 0) return null;

  const Icon = kind === 'unfixable' ? AlertTriangle : Shield;
  const iconColor = kind === 'unfixable' ? 'text-orange-500' : 'text-accent';
  const selectCls =
    'px-3 py-1.5 rounded-lg border border-gray-200 text-xs bg-white ' +
    'focus:outline-none focus:ring-2 focus:ring-accent/40';

  // Bulk approve/reject is offered only when the section is interactive and
  // actually has findings carrying a proposed code change.
  const bulkEnabled =
    kind === 'fixable' && !!(onApprove || onDecline) && approvable.length > 0;

  return (
    <div className="nephele-card">
      <div className="flex items-center justify-between mb-4 flex-wrap gap-3">
        <h2 className="text-lg font-semibold text-foreground flex items-center gap-2">
          <Icon className={`w-5 h-5 ${iconColor}`} /> {title} ({visible.length})
        </h2>
        <div className="flex items-center gap-2">
          <Filter className="w-4 h-4 text-muted-foreground" />
          <select value={tool} onChange={(e) => setTool(e.target.value)} className={selectCls}>
            <option value="">All tools</option>
            {tools.map((t) => <option key={t} value={t}>{t}</option>)}
          </select>
          <select value={severity} onChange={(e) => setSeverity(e.target.value)} className={selectCls}>
            <option value="">All severities</option>
            {severities.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </div>
      </div>

      {bulkEnabled && (
        <div className="flex items-center gap-2 mb-3 flex-wrap">
          <button
            onClick={() => approvable.forEach((f) => onApprove?.(f.__key))}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-accent/10
              text-accent hover:bg-accent/20 flex items-center gap-1"
          >
            <Check className="w-3.5 h-3.5" /> Approve all
          </button>
          <button
            onClick={() => approvable.forEach((f) => onDecline?.(f.__key))}
            className="px-3 py-1.5 rounded-lg text-xs font-medium bg-red-50
              text-red-600 hover:bg-red-100 flex items-center gap-1"
          >
            <X className="w-3.5 h-3.5" /> Reject all
          </button>
          <span className="text-xs text-muted-foreground">
            {approvable.length} fix{approvable.length !== 1 ? 'es' : ''} with a proposed code change
          </span>
        </div>
      )}

      {visible.length === 0 ? (
        <p className="text-sm text-muted-foreground py-4 text-center">
          No findings match the current filters.
        </p>
      ) : (
        <div className="space-y-3">
          {pageItems.map((f) => {
            const expanded = expandedId === f.__key;
            const toggle = () => setExpandedId(expanded ? null : f.__key);
            const action = actionState?.[f.__key] ?? 'pending';
            return kind === 'unfixable' ? (
              <UnfixableCard
                key={f.__key}
                finding={f}
                expanded={expanded}
                onToggle={toggle}
              />
            ) : (
              <FixableCard
                key={f.__key}
                finding={f}
                expanded={expanded}
                onToggle={toggle}
                action={action}
                onApprove={onApprove ? () => onApprove(f.__key) : undefined}
                onDecline={onDecline ? () => onDecline(f.__key) : undefined}
              />
            );
          })}
        </div>
      )}

      {pageCount > 1 && (
        <div className="flex items-center justify-center gap-3 mt-4">
          <button
            onClick={() => setPage(safePage - 1)}
            disabled={safePage === 0}
            className="flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-medium
              text-muted-foreground hover:bg-gray-100 disabled:opacity-40
              disabled:cursor-not-allowed transition-colors"
          >
            <ChevronLeft className="w-4 h-4" /> Previous
          </button>
          <span className="text-xs text-muted-foreground">
            Page {safePage + 1} of {pageCount}
          </span>
          <button
            onClick={() => setPage(safePage + 1)}
            disabled={safePage >= pageCount - 1}
            className="flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-medium
              text-muted-foreground hover:bg-gray-100 disabled:opacity-40
              disabled:cursor-not-allowed transition-colors"
          >
            Next <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}
    </div>
  );
};

// ── Cards ─────────────────────────────────────────────────────────────────────

// Remediation guidance: a clickable doc link when it's a URL (checkov/OPA
// guideline), else the plain text recommendation.
const GuidelineLink: React.FC<{ finding: SecurityScanFinding }> = ({ finding }) => {
  const g = (finding.guideline || finding.fix_guidance || '').trim();
  if (!g) return null;
  const isUrl = /^https?:\/\//i.test(g);
  return (
    <p className="text-xs text-muted-foreground">
      <span className="font-medium">How to fix: </span>
      {isUrl ? (
        <a href={g} target="_blank" rel="noreferrer" className="text-accent hover:underline">
          View remediation guide ↗
        </a>
      ) : (
        <span className="text-foreground">{g}</span>
      )}
    </p>
  );
};

const FixableCard: React.FC<{
  finding: SecurityScanFinding;
  expanded: boolean;
  onToggle: () => void;
  action?: FindingAction;
  onApprove?: () => void;
  onDecline?: () => void;
}> = ({ finding, expanded, onToggle, action = 'pending', onApprove, onDecline }) => {
  const fix = finding.proposed_fix;
  // Approve/Decline is offered ONLY for findings that carry an actual
  // proposed code change. A Trivy CVE (dependency_upgrade, no `proposed_fix`)
  // has no diff to review, so it is informational only — not committable.
  const canAct = !!(onApprove || onDecline) && !!fix;
  const border =
    canAct && action === 'approved' ? 'border-accent/30 bg-accent/5'
    : canAct && action === 'declined' ? 'border-red-200 bg-red-50'
    : 'border-gray-200';

  return (
    <div className={`rounded-xl border p-4 transition-all ${border}`}>
      <div className="flex items-center justify-between cursor-pointer" onClick={onToggle}>
        <div className="flex items-center gap-3">
          <span className={`px-2 py-0.5 rounded-full text-xs font-semibold border ${severityColor[finding.severity]}`}>
            {finding.severity}
          </span>
          <div>
            <p className="text-sm font-medium text-foreground">{finding.title || finding.rule_id}</p>
            <p className="text-xs text-muted-foreground">
              {finding.tool} · {finding.type}
              {finding.file ? ` · ${finding.file}${finding.line ? `:${finding.line}` : ''}` : ''}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {canAct && action !== 'pending' && (
            <span className={`text-xs font-medium ${action === 'approved' ? 'text-accent' : 'text-destructive'}`}>
              {action === 'approved' ? '✓ Approved' : '✗ Declined'}
            </span>
          )}
          {expanded
            ? <ChevronUp className="w-4 h-4 text-gray-400" />
            : <ChevronDown className="w-4 h-4 text-gray-400" />}
        </div>
      </div>

      {expanded && (
        <div className="mt-4 space-y-3">
          {finding.message && (
            <p className="text-sm text-muted-foreground">{finding.message}</p>
          )}
          <GuidelineLink finding={finding} />

          {finding.fix_type === 'dependency_upgrade' && finding.resource && (
            <p className="text-sm text-muted-foreground">
              Package: <span className="text-foreground">{finding.resource}</span>{' '}
              {finding.version}
              {finding.fixed_version && (
                <> → <span className="text-accent font-medium">{finding.fixed_version}</span></>
              )}
            </p>
          )}

          {fix && (fix.before || fix.after) && (
            <div className="grid grid-cols-2 gap-3">
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">Current</p>
                <CodeBlock code={fix.before || finding.code} language={langForFile(finding.file)} showLineNumbers={false} />
              </div>
              <div>
                <p className="text-xs font-medium text-accent mb-1">Proposed Fix</p>
                <CodeBlock code={fix.after} language={langForFile(finding.file)} showLineNumbers={false} />
              </div>
            </div>
          )}

          {!fix && finding.code && (
            <div>
              <p className="text-xs font-medium text-muted-foreground mb-1">Offending code</p>
              <CodeBlock code={finding.code} language={langForFile(finding.file)} showLineNumbers={false} />
            </div>
          )}

          <p className="text-xs text-muted-foreground italic">
            {fix?.reasoning || finding.fix_guidance}
          </p>

          {canAct && (
            <div className="flex gap-2">
              <button
                onClick={(e) => { e.stopPropagation(); onApprove?.(); }}
                className="px-4 py-2 rounded-lg text-sm font-medium bg-accent/10 text-accent
                  hover:bg-accent/20 flex items-center gap-1"
              >
                <Check className="w-3.5 h-3.5" /> Approve
              </button>
              <button
                onClick={(e) => { e.stopPropagation(); onDecline?.(); }}
                className="px-4 py-2 rounded-lg text-sm font-medium bg-red-50 text-red-600
                  hover:bg-red-100 flex items-center gap-1"
              >
                <X className="w-3.5 h-3.5" /> Decline
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

const UnfixableCard: React.FC<{
  finding: SecurityScanFinding;
  expanded: boolean;
  onToggle: () => void;
}> = ({ finding, expanded, onToggle }) => {
  // Unfixable findings are informational only — there's no per-finding action.
  // The decision (continue vs block) is made once at the security gate.
  return (
    <div className="rounded-xl border border-gray-200 p-4 transition-all">
      <div className="flex items-center justify-between cursor-pointer" onClick={onToggle}>
        <div className="flex items-center gap-3">
          <span className={`px-2 py-0.5 rounded-full text-xs font-semibold border ${severityColor[finding.severity]}`}>
            {finding.severity}
          </span>
          <div>
            <p className="text-sm font-medium text-foreground">{finding.title || finding.rule_id}</p>
            <p className="text-xs text-muted-foreground">
              {finding.tool} · {finding.type}
              {finding.resource ? ` · ${finding.resource}` : ''}
            </p>
          </div>
        </div>
        {expanded
          ? <ChevronUp className="w-4 h-4 text-gray-400" />
          : <ChevronDown className="w-4 h-4 text-gray-400" />}
      </div>

      {expanded && (
        <div className="mt-4 space-y-2">
          {finding.message && (
            <p className="text-sm text-muted-foreground">{finding.message}</p>
          )}
          <GuidelineLink finding={finding} />
          {finding.version && (
            <p className="text-xs text-muted-foreground">
              Installed version: <span className="text-foreground">{finding.version}</span>
            </p>
          )}
          <p className="text-xs text-muted-foreground">
            Recommended action: <span className="text-foreground">{finding.fix_guidance}</span>
          </p>
          {finding.file && (
            <p className="text-xs text-muted-foreground">
              Location: {finding.file}{finding.line ? `:${finding.line}` : ''}
            </p>
          )}
        </div>
      )}
    </div>
  );
};
