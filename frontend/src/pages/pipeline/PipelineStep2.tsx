import React, { useState, useEffect } from 'react';
import { mockVulnerabilityFindings } from '@/data/mockData';
import { useNavigate } from 'react-router-dom';
import { Shield, AlertTriangle, ChevronRight, ChevronDown, ChevronUp, Check, X, ExternalLink, GitBranch } from 'lucide-react';
import { CodeBlock } from '@/components/shared/CodeBlock';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import type { FixableVulnerability, UnfixableVulnerability, VulnerabilityFindings } from '@/types/pipeline-ui';

const severityColor: Record<string, string> = {
  CRITICAL: 'bg-red-100 text-red-700 border-red-200',
  HIGH:     'bg-orange-100 text-orange-600 border-orange-200',
  MEDIUM:   'bg-yellow-100 text-yellow-600 border-yellow-200',
  LOW:      'bg-blue-100 text-blue-600 border-blue-200',
};

const PipelineStep2: React.FC = () => {
  const navigate = useNavigate();
  const [findings, setFindings] = useState<VulnerabilityFindings>(mockVulnerabilityFindings as VulnerabilityFindings);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [commitToGH, setCommitToGH] = useState(false);
  const [revealedFixable, setRevealedFixable] = useState<Set<string>>(new Set());
  const [revealedUnfixable, setRevealedUnfixable] = useState<Set<string>>(new Set());
  const [showSandbox, setShowSandbox] = useState(true);
  const [sandboxPhase, setSandboxPhase] = useState<'creating' | 'running' | 'destroying' | 'complete'>('creating');

  const approvedCount = findings.fixable.filter(f => f.userAction === 'approved').length;
  const declinedCount = findings.fixable.filter(f => f.userAction === 'declined').length;
  const acknowledgedCount = findings.unfixable.filter(f => f.acknowledged).length;

  const setFixableAction = (id: string, action: 'approved' | 'declined') =>
    setFindings(prev => ({ ...prev, fixable: prev.fixable.map(f => f.id === id ? { ...f, userAction: action } : f) }));

  const acknowledgeUnfixable = (id: string) =>
    setFindings(prev => ({ ...prev, unfixable: prev.unfixable.map(f => f.id === id ? { ...f, acknowledged: true, userAction: 'acknowledged' as const } : f) }));

  useEffect(() => { window.scrollTo(0, 0); }, []);

  useEffect(() => {
    const timers = [
      setTimeout(() => setSandboxPhase('running'), 1500),
      setTimeout(() => setSandboxPhase('complete'), 2500),
      setTimeout(() => setShowSandbox(false), 3500),
    ];
    return () => timers.forEach(clearTimeout);
  }, []);

  useEffect(() => {
    const timers = findings.fixable.map((f, i) =>
      setTimeout(() => setRevealedFixable(prev => new Set([...prev, f.id])), 3500 + i * 150)
    );
    return () => timers.forEach(clearTimeout);
  }, []);

  useEffect(() => {
    const timers = findings.unfixable.map((f, i) =>
      setTimeout(() => setRevealedUnfixable(prev => new Set([...prev, f.id])), 3500 + findings.fixable.length * 150 + i * 150)
    );
    return () => timers.forEach(clearTimeout);
  }, []);

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Source Code Analysis</h1>
        <p className="text-sm text-muted-foreground mt-1">Security vulnerabilities detected in your codebase</p>
      </div>

      {showSandbox && (
        <SandboxAnimation phase={sandboxPhase} message="Scanning codebase for security vulnerabilities..." />
      )}

      {!showSandbox && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
          <StatCard label="Critical" value={String(findings.fixable.filter(f => f.severity === 'CRITICAL').length + findings.unfixable.filter(f => f.severity === 'CRITICAL').length)} color="text-red-600" />
          <StatCard label="High" value={String(findings.fixable.filter(f => f.severity === 'HIGH').length + findings.unfixable.filter(f => f.severity === 'HIGH').length)} color="text-orange-500" />
          <StatCard label="Fixable" value={`${findings.fixable.length} (${Math.round(findings.fixable.length / (findings.fixable.length + findings.unfixable.length) * 100)}%)`} color="text-accent" />
          <StatCard label="Unfixable" value={String(findings.unfixable.length)} color="text-muted-foreground" />
        </div>
      )}

      {!showSandbox && (
        <div className="nephele-card">
          <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
            <Shield className="w-5 h-5 text-accent" /> Fixable Vulnerabilities
          </h2>
          <div className="space-y-3">
            {findings.fixable.map(vuln => (
              <FixableCard key={vuln.id} vuln={vuln} expanded={expandedId === vuln.id} onToggle={() => setExpandedId(expandedId === vuln.id ? null : vuln.id)} onApprove={() => setFixableAction(vuln.id, 'approved')} onDecline={() => setFixableAction(vuln.id, 'declined')} isRevealed={revealedFixable.has(vuln.id)} />
            ))}
          </div>
        </div>
      )}

      {!showSandbox && (
        <div className="nephele-card">
          <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
            <AlertTriangle className="w-5 h-5 text-orange-500" /> Unfixable Vulnerabilities
          </h2>
          <div className="space-y-3">
            {findings.unfixable.map(vuln => (
              <UnfixableCard key={vuln.id} vuln={vuln} expanded={expandedId === vuln.id} onToggle={() => setExpandedId(expandedId === vuln.id ? null : vuln.id)} onAcknowledge={() => acknowledgeUnfixable(vuln.id)} isRevealed={revealedUnfixable.has(vuln.id)} />
            ))}
          </div>
        </div>
      )}

      {!showSandbox && approvedCount > 0 && (
        <div className="nephele-card">
          <h2 className="text-lg font-semibold text-foreground mb-3 flex items-center gap-2">
            <GitBranch className="w-5 h-5 text-accent" /> Commit Changes to GitHub
          </h2>
          <p className="text-sm text-muted-foreground mb-3">{approvedCount} approved fix{approvedCount !== 1 ? 'es' : ''} ready to commit</p>
          <button onClick={() => setCommitToGH(!commitToGH)} className={`flex items-center gap-2 px-4 py-2.5 rounded-lg text-sm font-medium transition-all ${commitToGH ? 'bg-accent/10 text-accent border border-accent/30' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'}`}>
            <div className={`w-4 h-4 rounded border flex items-center justify-center ${commitToGH ? 'bg-accent border-accent' : 'border-gray-400'}`}>
              {commitToGH && <Check className="w-3 h-3 text-white" />}
            </div>
            Commit approved fixes to branch nephele/security-fixes
          </button>
        </div>
      )}

      {!showSandbox && (
        <div className="nephele-card bg-gray-50">
          <h3 className="font-semibold text-foreground mb-2">Summary</h3>
          <div className="grid grid-cols-2 gap-2 text-sm">
            <p className="text-muted-foreground">Fixable: <span className="text-foreground font-medium">{findings.fixable.length}</span></p>
            <p className="text-muted-foreground">Approved: <span className="text-accent font-medium">{approvedCount}</span></p>
            <p className="text-muted-foreground">Declined: <span className="text-destructive font-medium">{declinedCount}</span></p>
            <p className="text-muted-foreground">Unfixable Acknowledged: <span className="text-foreground font-medium">{acknowledgedCount}/{findings.unfixable.length}</span></p>
          </div>
        </div>
      )}

      {!showSandbox && (
        <div className="flex items-center justify-between">
          <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/start'); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">Back</button>
          <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/architecture'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2">
            Proceed to Architecture <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}
    </div>
  );
};

const FixableCard: React.FC<{ vuln: FixableVulnerability; expanded: boolean; onToggle: () => void; onApprove: () => void; onDecline: () => void; isRevealed: boolean }> = ({ vuln, expanded, onToggle, onApprove, onDecline, isRevealed }) => (
  <div className={`rounded-xl border p-4 transition-all ${isRevealed ? 'animate-fade-slide-in opacity-100' : 'opacity-0'} ${vuln.userAction === 'approved' ? 'border-accent/30 bg-accent/5' : vuln.userAction === 'declined' ? 'border-red-200 bg-red-50' : 'border-gray-200'}`}>
    <div className="flex items-center justify-between cursor-pointer" onClick={onToggle}>
      <div className="flex items-center gap-3">
        <span className={`px-2 py-0.5 rounded-full text-xs font-semibold border ${severityColor[vuln.severity]}`}>{vuln.severity}</span>
        <div>
          <p className="text-sm font-medium text-foreground">{vuln.title}</p>
          <p className="text-xs text-muted-foreground">{vuln.tool} · {vuln.type}{vuln.location ? ` · ${vuln.location}` : ''}</p>
        </div>
      </div>
      <div className="flex items-center gap-2">
        {vuln.userAction !== 'pending' && <span className={`text-xs font-medium ${vuln.userAction === 'approved' ? 'text-accent' : 'text-destructive'}`}>{vuln.userAction === 'approved' ? '✓ Approved' : '✗ Declined'}</span>}
        {expanded ? <ChevronUp className="w-4 h-4 text-gray-400" /> : <ChevronDown className="w-4 h-4 text-gray-400" />}
      </div>
    </div>
    {expanded && (
      <div className="mt-4 space-y-3">
        {vuln.package && <p className="text-sm text-muted-foreground">Package: <span className="text-foreground">{vuln.package}</span> {vuln.currentVersion} → <span className="text-accent font-medium">{vuln.recommendedVersion}</span></p>}
        <div className="grid grid-cols-2 gap-3">
          <div><p className="text-xs font-medium text-muted-foreground mb-1">Current</p><CodeBlock code={vuln.autoFix.before} language="python" /></div>
          <div><p className="text-xs font-medium text-accent mb-1">Suggested Fix</p><CodeBlock code={vuln.autoFix.after} language="python" /></div>
        </div>
        <p className="text-xs text-muted-foreground italic">{vuln.autoFix.reasoning}</p>
        <div className="flex gap-2">
          <button onClick={e => { e.stopPropagation(); onApprove(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-accent/10 text-accent hover:bg-accent/20 flex items-center gap-1"><Check className="w-3.5 h-3.5" /> Approve</button>
          <button onClick={e => { e.stopPropagation(); onDecline(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-red-50 text-red-600 hover:bg-red-100 flex items-center gap-1"><X className="w-3.5 h-3.5" /> Decline</button>
        </div>
      </div>
    )}
  </div>
);

const UnfixableCard: React.FC<{ vuln: UnfixableVulnerability; expanded: boolean; onToggle: () => void; onAcknowledge: () => void; isRevealed: boolean }> = ({ vuln, expanded, onToggle, onAcknowledge, isRevealed }) => (
  <div className={`rounded-xl border p-4 transition-all ${isRevealed ? 'animate-fade-slide-in opacity-100' : 'opacity-0'} ${vuln.acknowledged ? 'border-gray-200 bg-gray-50' : 'border-gray-200'}`}>
    <div className="flex items-center justify-between cursor-pointer" onClick={onToggle}>
      <div className="flex items-center gap-3">
        <span className={`px-2 py-0.5 rounded-full text-xs font-semibold border ${severityColor[vuln.severity]}`}>{vuln.severity}</span>
        <div>
          <p className="text-sm font-medium text-foreground">{vuln.title}</p>
          <p className="text-xs text-muted-foreground">{vuln.tool} · {vuln.type}</p>
        </div>
      </div>
      <div className="flex items-center gap-2">
        {vuln.acknowledged && <span className="text-xs font-medium text-gray-500">✓ Acknowledged</span>}
        {expanded ? <ChevronUp className="w-4 h-4 text-gray-400" /> : <ChevronDown className="w-4 h-4 text-gray-400" />}
      </div>
    </div>
    {expanded && (
      <div className="mt-4 space-y-3">
        <p className="text-sm text-muted-foreground">{vuln.description}</p>
        <p className="text-xs text-muted-foreground">Root cause: <span className="text-foreground">{vuln.rootCause}</span></p>
        <div className="space-y-2">
          {vuln.solutions.map((sol, i) => (
            <div key={i} className="flex items-center gap-3 p-3 rounded-lg bg-gray-50">
              <div className="flex-1">
                <p className="text-sm font-medium text-foreground">{sol.title}</p>
                {sol.description && <p className="text-xs text-muted-foreground">{sol.description}</p>}
                {sol.effort && <p className="text-xs text-muted-foreground">Effort: {sol.effort} · {sol.timeline}</p>}
              </div>
              {sol.link && <button className="text-xs text-accent hover:underline flex items-center gap-1">View <ExternalLink className="w-3 h-3" /></button>}
            </div>
          ))}
        </div>
        {!vuln.acknowledged && <button onClick={e => { e.stopPropagation(); onAcknowledge(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-gray-100 text-foreground hover:bg-gray-200">Acknowledge</button>}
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

export default PipelineStep2;
