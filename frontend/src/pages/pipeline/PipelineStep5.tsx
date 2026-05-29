import React, { useState, useEffect } from 'react';
import { mockIaCAudit } from '@/data/mockData';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, ChevronRight, ChevronDown, ChevronUp, Shield, Container, FileCheck, Code, Check, X, Loader2 } from 'lucide-react';
import { CodeBlock } from '@/components/shared/CodeBlock';
import type { IaCFinding } from '@/types/pipeline-ui';
import { usePipelineRun } from '@/hooks/usePipelineRun';

const severityColor: Record<string, string> = {
  CRITICAL: 'bg-destructive/10 text-destructive border-destructive/20',
  HIGH: 'bg-orange-500/10 text-orange-600 border-orange-500/20',
  MEDIUM: 'bg-yellow-500/10 text-yellow-600 border-yellow-500/20',
  LOW: 'bg-secondary/10 text-secondary border-secondary/20',
};

const PipelineStep5: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError } = usePipelineRun(runId);
  const audit = mockIaCAudit;
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const allFindings = [...audit.checkov.findings, ...audit.trivy.findings];
  const fixable = allFindings.filter(f => f.fixable);
  const unfixable = allFindings.filter(f => !f.fixable);
  const [findings, setFindings] = useState<IaCFinding[]>(allFindings as IaCFinding[]);
  const [revealed, setRevealed] = useState<Set<string>>(new Set());

  useEffect(() => { window.scrollTo(0, 0); }, []);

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

  const setAction = (id: string, action: IaCFinding['userAction']) => {
    setFindings(prev => prev.map(f => f.id === id ? { ...f, userAction: action } : f));
  };

  useEffect(() => {
    findings.forEach((finding, index) => {
      const timer = setTimeout(() => {
        setRevealed(prev => new Set([...prev, finding.id]));
      }, index * 150);
      return () => clearTimeout(timer);
    });
  }, [findings]);

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">IaC Security & Compliance</h1>
        <p className="text-sm text-muted-foreground mt-1">Infrastructure security audit results</p>
      </div>

      {runData?.iac_audit_report ? (
        <div className="rounded-lg border border-accent/20 bg-accent/5 px-4 py-3 text-sm text-foreground flex items-start gap-2">
          <Shield className="w-4 h-4 mt-0.5 text-accent" />
          <span>
            Showing IaC audit results from the live pipeline run.
            <span className="ml-2 text-muted-foreground">
              {runData.iac_audit_report.fixable_findings.length} fixable ·
              {' '}{runData.iac_audit_report.unfixable_findings.length} unfixable ·
              compliance <strong>{runData.iac_audit_report.compliance_passed ? 'PASSED' : 'FAILED'}</strong>.
            </span>
            <span className="block text-xs text-muted-foreground mt-1">
              The grouped per-tool breakdown (Checkov / Trivy / OPA) shown below is a placeholder until the backend
              tags each finding by source tool.
            </span>
          </span>
        </div>
      ) : (
        <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700 flex items-start gap-2">
          <AlertCircle className="w-4 h-4 mt-0.5" />
          <span>
            <strong>Awaiting pipeline stage.</strong> The IaC security audit runs after Terraform generation —
            current pipeline stage is <span className="font-mono">{runData?.stage || 'queued'}</span>.
            Results will appear here once <span className="font-mono">iac_security_scan</span> finishes for run{' '}
            <span className="font-mono">{runId.slice(0, 8)}</span>.
          </span>
        </div>
      )}

      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <SummaryCard icon={<Shield className="w-5 h-5" />} label="Checkov" value={`${audit.checkov.failed} findings`} detail={`${audit.checkov.totalChecks} checks run`} />
        <SummaryCard icon={<Container className="w-5 h-5" />} label="Trivy" value={`${audit.trivy.vulnerabilities} findings`} detail={`${audit.trivy.imagesScanned} images scanned`} />
        <SummaryCard icon={<FileCheck className="w-5 h-5" />} label="OPA Built-in" value={`${audit.opaBuiltIn.violations} violations`} detail={`${audit.opaBuiltIn.policiesRun} policies`} />
        <SummaryCard icon={<Code className="w-5 h-5" />} label="OPA Custom" value={`${audit.opaCustom.violations} violation`} detail={`${audit.opaCustom.policiesRun} policies`} />
      </div>

      <div className="nephele-card bg-muted/30 p-4">
        <div className="flex items-center justify-between text-sm">
          <span className="text-muted-foreground">Total findings: <span className="text-foreground font-semibold">{allFindings.length}</span></span>
          <span className="text-muted-foreground">Fixable: <span className="text-accent font-semibold">{fixable.length} ({Math.round(fixable.length / allFindings.length * 100)}%)</span></span>
          <span className="text-muted-foreground">Unfixable: <span className="text-foreground font-semibold">{unfixable.length}</span></span>
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4">Fixable Security Findings</h2>
        <div className="space-y-3">
          {findings.filter(f => f.fixable).map(finding => (
            <FindingCard
              key={finding.id}
              finding={finding}
              expanded={expandedId === finding.id}
              onToggle={() => setExpandedId(expandedId === finding.id ? null : finding.id)}
              onApprove={() => setAction(finding.id, 'approved')}
              onDecline={() => setAction(finding.id, 'declined')}
              isRevealed={revealed.has(finding.id)}
            />
          ))}
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4">Unfixable Compliance Gaps</h2>
        <div className="space-y-3">
          {findings.filter(f => !f.fixable).map(finding => (
            <FindingCard
              key={finding.id}
              finding={finding}
              expanded={expandedId === finding.id}
              onToggle={() => setExpandedId(expandedId === finding.id ? null : finding.id)}
              onApprove={() => setAction(finding.id, 'acknowledged')}
              onDecline={() => {}}
              isUnfixable
              isRevealed={revealed.has(finding.id)}
            />
          ))}
        </div>
      </div>

      {audit.opaCustom.violatingPolicy && (
        <div className="nephele-card border-orange-500/20">
          <h3 className="text-sm font-semibold text-orange-600 mb-1">Custom Policy Violation</h3>
          <p className="text-sm text-foreground">{audit.opaCustom.violatingPolicy.name}</p>
          <p className="text-xs text-muted-foreground mt-1">{audit.opaCustom.violatingPolicy.violation}</p>
        </div>
      )}

      <div className="flex items-center justify-between">
        <button onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/terraform`); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">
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

const FindingCard: React.FC<{
  finding: IaCFinding;
  expanded: boolean;
  onToggle: () => void;
  onApprove: () => void;
  onDecline: () => void;
  isUnfixable?: boolean;
  isRevealed?: boolean;
}> = ({ finding, expanded, onToggle, onApprove, onDecline, isUnfixable, isRevealed = true }) => (
  <div className={`rounded-xl border p-4 transition-all ${isRevealed ? 'animate-fade-slide-in opacity-100' : 'opacity-0'} ${
    finding.userAction === 'approved' ? 'border-accent/30 bg-accent/5' :
    finding.userAction === 'declined' ? 'border-red-200 bg-red-50' :
    finding.userAction === 'acknowledged' ? 'border-gray-200 bg-gray-50' : 'border-gray-200'
  }`}>
    <div className="flex items-center justify-between cursor-pointer" onClick={onToggle}>
      <div className="flex items-center gap-3">
        <span className={`px-2 py-0.5 rounded-full text-xs font-semibold border ${severityColor[finding.severity]}`}>{finding.severity}</span>
        <div>
          <p className="text-sm font-medium text-foreground">{finding.title}</p>
          <p className="text-xs text-muted-foreground">{finding.tool}{finding.checkId ? ` (${finding.checkId})` : ''}{finding.resource ? ` · ${finding.resource}` : ''}</p>
        </div>
      </div>
      {expanded ? <ChevronUp className="w-4 h-4 text-muted-foreground" /> : <ChevronDown className="w-4 h-4 text-muted-foreground" />}
    </div>
    {expanded && (
      <div className="mt-4 space-y-3">
        {finding.currentValue && finding.suggestedValue && (
          <div className="grid grid-cols-2 gap-3">
            <div>
              <p className="text-xs font-medium text-muted-foreground mb-1">Current</p>
              <CodeBlock code={finding.currentValue} language="hcl" />
            </div>
            <div>
              <p className="text-xs font-medium text-accent mb-1">Suggested Fix</p>
              <CodeBlock code={finding.suggestedValue} language="hcl" />
            </div>
          </div>
        )}
        {finding.solution && <p className="text-sm text-muted-foreground">{finding.solution}</p>}
        {finding.image && <p className="text-xs text-muted-foreground">Image: {finding.image} ({finding.vulnCount} vulnerabilities)</p>}
        <div className="flex gap-2">
          {!isUnfixable ? (
            <>
              <button onClick={e => { e.stopPropagation(); onApprove(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-accent/10 text-accent hover:bg-accent/20 flex items-center gap-1">
                <Check className="w-3.5 h-3.5" /> Approve Fix
              </button>
              <button onClick={e => { e.stopPropagation(); onDecline(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-red-50 text-red-600 hover:bg-red-100 flex items-center gap-1">
                <X className="w-3.5 h-3.5" /> Decline
              </button>
            </>
          ) : (
            <button onClick={e => { e.stopPropagation(); onApprove(); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-gray-100 text-foreground hover:bg-gray-200">
              Acknowledge
            </button>
          )}
        </div>
      </div>
    )}
  </div>
);

const SummaryCard: React.FC<{ icon: React.ReactNode; label: string; value: string; detail: string }> = ({ icon, label, value, detail }) => (
  <div className="nephele-card p-4">
    <div className="flex items-center gap-2 text-accent mb-2">{icon}<span className="text-xs font-semibold text-muted-foreground">{label}</span></div>
    <p className="text-lg font-bold text-foreground">{value}</p>
    <p className="text-xs text-muted-foreground">{detail}</p>
  </div>
);

export default PipelineStep5;
