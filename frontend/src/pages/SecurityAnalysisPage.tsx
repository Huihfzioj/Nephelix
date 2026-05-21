import React, { useState, useEffect } from 'react';
import {
  Shield,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Search,
  Loader2,
  AlertCircle,
  CheckCircle2,
} from 'lucide-react';
import { CodeBlock } from '@/components/shared/CodeBlock';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import { apiClient } from '@/api/client';
import type { SecurityScanFinding, SecurityScanSummary } from '@/api/client';

type ScanState = 'idle' | 'pending' | 'running' | 'completed' | 'failed';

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

const findingKey = (f: SecurityScanFinding, i: number) =>
  `${f.rule_id}-${f.file}-${f.line}-${i}`;

const SecurityAnalysisPage: React.FC = () => {
  const [repoUrl, setRepoUrl] = useState('');
  const [scanId, setScanId] = useState<string | null>(null);
  const [state, setState] = useState<ScanState>('idle');
  const [findings, setFindings] = useState<SecurityScanFinding[]>([]);
  const [summary, setSummary] = useState<SecurityScanSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  // ── Poll the scan status while it is pending / running ────────────────────
  useEffect(() => {
    if (!scanId || (state !== 'pending' && state !== 'running')) return;

    const interval = setInterval(async () => {
      try {
        const res = await apiClient.getSecurityScanStatus(scanId);
        setState(res.status);
        setFindings(res.findings || []);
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
  const fixable = findings.filter((f) => f.fixable);
  const unfixable = findings.filter((f) => !f.fixable);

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

          {fixable.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Shield className="w-5 h-5 text-accent" /> Fixable Vulnerabilities ({fixable.length})
              </h2>
              <div className="space-y-3">
                {fixable.map((f, i) => {
                  const key = findingKey(f, i);
                  return (
                    <FixableCard
                      key={key}
                      finding={f}
                      expanded={expandedId === key}
                      onToggle={() => setExpandedId(expandedId === key ? null : key)}
                    />
                  );
                })}
              </div>
            </div>
          )}

          {unfixable.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <AlertTriangle className="w-5 h-5 text-orange-500" /> Unfixable Vulnerabilities ({unfixable.length})
              </h2>
              <div className="space-y-3">
                {unfixable.map((f, i) => {
                  const key = findingKey(f, i);
                  return (
                    <UnfixableCard
                      key={key}
                      finding={f}
                      expanded={expandedId === key}
                      onToggle={() => setExpandedId(expandedId === key ? null : key)}
                    />
                  );
                })}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
};

// ── Cards ─────────────────────────────────────────────────────────────────────

const FixableCard: React.FC<{
  finding: SecurityScanFinding;
  expanded: boolean;
  onToggle: () => void;
}> = ({ finding, expanded, onToggle }) => {
  const fix = finding.proposed_fix;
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
              {finding.file ? ` · ${finding.file}${finding.line ? `:${finding.line}` : ''}` : ''}
            </p>
          </div>
        </div>
        {expanded
          ? <ChevronUp className="w-4 h-4 text-gray-400" />
          : <ChevronDown className="w-4 h-4 text-gray-400" />}
      </div>

      {expanded && (
        <div className="mt-4 space-y-3">
          {finding.message && (
            <p className="text-sm text-muted-foreground">{finding.message}</p>
          )}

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
        </div>
      )}
    </div>
  );
};

const UnfixableCard: React.FC<{
  finding: SecurityScanFinding;
  expanded: boolean;
  onToggle: () => void;
}> = ({ finding, expanded, onToggle }) => (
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

const StatCard: React.FC<{ label: string; value: string; color: string }> = ({ label, value, color }) => (
  <div className="nephele-card p-4 text-center">
    <p className={`text-2xl font-bold ${color}`}>{value}</p>
    <p className="text-xs text-muted-foreground mt-1">{label}</p>
  </div>
);

export default SecurityAnalysisPage;
