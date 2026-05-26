import React, { useState, useEffect, useMemo } from 'react';
import {
  Shield,
  AlertTriangle,
  Search,
  Loader2,
  AlertCircle,
  CheckCircle2,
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
import { apiClient } from '@/api/client';
import type { SecurityScanSummary, FixToCommit } from '@/api/client';

type ScanState = 'idle' | 'pending' | 'running' | 'completed' | 'failed';

const SecurityAnalysisPage: React.FC = () => {
  const [repoUrl, setRepoUrl] = useState('');
  const [scanId, setScanId] = useState<string | null>(null);
  const [state, setState] = useState<ScanState>('idle');
  const [findings, setFindings] = useState<ScanFinding[]>([]);
  const [summary, setSummary] = useState<SecurityScanSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [actions, setActions] = useState<Record<string, FindingAction>>({});

  // ── Poll the scan status while it is pending / running ────────────────────
  useEffect(() => {
    if (!scanId || (state !== 'pending' && state !== 'running')) return;

    const interval = setInterval(async () => {
      try {
        const res = await apiClient.getSecurityScanStatus(scanId);
        setState(res.status);
        setFindings(withKeys(res.findings || []));
        setSummary(res.summary);
        setError(res.error);
      } catch {
        setState('failed');
        setError('Failed to fetch scan status. Is the API reachable?');
      }
    }, 3000);

    return () => clearInterval(interval);
  }, [scanId, state]);

  const startScan = async () => {
    const url = repoUrl.trim();
    if (!url) return;
    setError(null);
    setFindings([]);
    setSummary(null);
    setExpandedId(null);
    setActions({});
    setScanId(null);
    setState('pending');
    try {
      const res = await apiClient.startSecurityScan(url);
      setScanId(res.scan_id);
    } catch {
      setState('failed');
      setError('Could not start the scan. Is the API reachable?');
    }
  };

  const scanning = state === 'pending' || state === 'running';
  const fixable = useMemo(() => findings.filter((f) => f.fixable), [findings]);
  const unfixable = useMemo(() => findings.filter((f) => !f.fixable), [findings]);

  // Approved findings that carry a real proposed code change → ready to commit.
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

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Security Analysis</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Scan a repository for source-code security vulnerabilities
        </p>
      </div>

      {/* ── Repository input ─────────────────────────────────────────────── */}
      <div className="nephele-card">
        <label className="text-sm font-medium text-foreground">Repository URL</label>
        <div className="flex gap-3 mt-2">
          <input
            type="text"
            value={repoUrl}
            onChange={(e) => setRepoUrl(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter' && !scanning) startScan(); }}
            placeholder="https://github.com/owner/repo"
            disabled={scanning}
            className="flex-1 px-4 py-2.5 rounded-lg border border-gray-200 text-sm
              focus:outline-none focus:ring-2 focus:ring-accent/40 disabled:bg-gray-50"
          />
          <button
            onClick={startScan}
            disabled={scanning || !repoUrl.trim()}
            className="nephele-gradient-cta text-white px-6 py-2.5 rounded-lg font-semibold
              shadow-lg hover:brightness-110 transition-all flex items-center gap-2
              disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {scanning
              ? <><Loader2 className="w-4 h-4 animate-spin" /> Scanning…</>
              : <><Search className="w-4 h-4" /> Run Scan</>}
          </button>
        </div>
      </div>

      {/* ── Scanning animation ───────────────────────────────────────────── */}
      {scanning && (
        <SandboxAnimation
          phase={state === 'pending' ? 'creating' : 'running'}
          message="Scanning codebase for security vulnerabilities…"
        />
      )}

      {/* ── Error banner ─────────────────────────────────────────────────── */}
      {state === 'failed' && (
        <div className="nephele-card border-red-200 bg-red-50 flex items-start gap-3">
          <AlertCircle className="w-5 h-5 text-red-600 flex-shrink-0 mt-0.5" />
          <div>
            <p className="text-sm font-medium text-red-700">Scan failed</p>
            <p className="text-xs text-red-600 mt-0.5">{error || 'Unknown error.'}</p>
          </div>
        </div>
      )}

      {/* ── Results ──────────────────────────────────────────────────────── */}
      {state === 'completed' && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <StatCard label="Critical" value={String(summary?.critical ?? 0)} color="text-red-600" />
            <StatCard label="High" value={String(summary?.high ?? 0)} color="text-orange-500" />
            <StatCard label="Fixable" value={String(fixable.length)} color="text-accent" />
            <StatCard label="Unfixable" value={String(unfixable.length)} color="text-muted-foreground" />
          </div>

          <div className={`nephele-card flex items-center gap-3 ${
            summary?.compliance_passed ? 'border-accent/30 bg-accent/5' : 'border-orange-200 bg-orange-50'
          }`}>
            {summary?.compliance_passed
              ? <CheckCircle2 className="w-5 h-5 text-accent" />
              : <AlertTriangle className="w-5 h-5 text-orange-500" />}
            <p className="text-sm font-medium text-foreground">
              {summary?.compliance_passed
                ? 'Compliance passed — no unfixable high/critical findings.'
                : 'Compliance failed — unfixable high/critical findings present.'}
            </p>
          </div>

          {findings.length === 0 && (
            <div className="nephele-card text-center py-10">
              <Shield className="w-10 h-10 text-accent mx-auto mb-2" />
              <p className="text-sm font-medium text-foreground">No vulnerabilities found</p>
              <p className="text-xs text-muted-foreground mt-1">This repository came back clean.</p>
            </div>
          )}

          {/* Unfixable first — they need attention and cannot be auto-remediated. */}
          <FindingsSection
            title="Unfixable Vulnerabilities"
            kind="unfixable"
            findings={unfixable}
            expandedId={expandedId}
            setExpandedId={setExpandedId}
          />
          <FindingsSection
            title="Fixable Vulnerabilities"
            kind="fixable"
            findings={fixable}
            expandedId={expandedId}
            setExpandedId={setExpandedId}
            actionState={actions}
            onApprove={(key) => setActions((prev) => ({ ...prev, [key]: 'approved' }))}
            onDecline={(key) => setActions((prev) => ({ ...prev, [key]: 'declined' }))}
          />

          {/* Commits the approved proposed fixes to a branch + opens a PR. */}
          <CommitToGitHubCard
            fixes={approvedFixes}
            onCommit={(fx) => apiClient.commitSecurityFixes(repoUrl, fx)}
          />
        </>
      )}
    </div>
  );
};

export default SecurityAnalysisPage;
