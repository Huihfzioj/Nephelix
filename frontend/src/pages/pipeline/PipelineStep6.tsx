import React, { useState, useEffect } from 'react';
import { mockApprovalGate, mockAnalysis } from '@/data/mockData';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, Check, X, MessageSquare, Shield, DollarSign, GitPullRequest, Network, FileText, Loader2 } from 'lucide-react';
import { apiClient } from '@/api/client';
import { usePipelineRun } from '@/hooks/usePipelineRun';

const tabs = [
  { id: 'findings', label: 'Findings', icon: Shield },
  { id: 'architecture', label: 'Architecture', icon: Network },
  { id: 'cost', label: 'Cost', icon: DollarSign },
  { id: 'github', label: 'GitHub PR', icon: GitPullRequest },
];

const PipelineStep6: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { data: runData, loading: runLoading, error: runError, refetch } = usePipelineRun(runId);

  const gate = mockApprovalGate;
  const [activeTab, setActiveTab] = useState('findings');
  const [comment, setComment] = useState('');
  const [decision, setDecision] = useState<'pending' | 'approved' | 'rejected' | 'changes_requested'>('pending');
  // Tracks an in-flight POST /approval call so the buttons can show a
  // spinner and we can disable them all together while waiting for the
  // backend to acknowledge the decision.
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // Real summary values from the live run (fall back to mock when absent).
  const realSecurity = runData?.security_summary as
    | { compliance_passed?: boolean; critical?: number; high?: number; fixable?: number; unfixable?: number }
    | undefined;
  const realArch = runData?.architecture as { primary_language?: string; architecture_type?: string } | undefined;

  // Backend signals readiness via status === 'awaiting_approval'.  If we
  // landed here too early, show a "waiting" state so the user understands
  // the pipeline hasn't actually paused at the gate yet.
  const atGate = runData?.status === 'awaiting_approval';

  const submitDecision = async (approved: boolean) => {
    if (!runId) return;
    setSubmitError(null);
    setSubmitting(true);
    try {
      await apiClient.approvePipeline(runId, { approved, comment });
      setDecision(approved ? 'approved' : 'rejected');
      // After approving, the backend flips status from awaiting_approval
      // back to 'resuming' and continues the pipeline; refresh state so
      // any subsequent navigation reflects that.
      await refetch();
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : 'Failed to submit decision.');
    } finally {
      setSubmitting(false);
    }
  };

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

  if (decision === 'approved') {
    return (
      <div className="max-w-2xl mx-auto text-center py-20">
        <div className="w-16 h-16 rounded-full bg-accent/10 flex items-center justify-center mx-auto mb-4">
          <Check className="w-8 h-8 text-accent" />
        </div>
        <h1 className="text-2xl font-bold text-foreground mb-2">Pipeline Approved</h1>
        <p className="text-muted-foreground mb-6">Infrastructure deployment is starting...</p>
        <button onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/deployment`); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold">
          View Deployment
        </button>
      </div>
    );
  }

  if (decision === 'rejected') {
    return (
      <div className="max-w-2xl mx-auto text-center py-20">
        <div className="w-16 h-16 rounded-full bg-red-100 flex items-center justify-center mx-auto mb-4">
          <X className="w-8 h-8 text-red-600" />
        </div>
        <h1 className="text-2xl font-bold text-foreground mb-2">Pipeline Rejected</h1>
        <p className="text-muted-foreground mb-6">The pipeline has been cancelled.</p>
        <button onClick={() => navigate('/dashboard')} className="px-6 py-2.5 rounded-lg text-sm font-medium border border-gray-300 text-gray-600 hover:bg-gray-50">
          Return to Dashboard
        </button>
      </div>
    );
  }

  return (
    <div className="max-w-5xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Human Approval Gate</h1>
        <p className="text-sm text-muted-foreground mt-1">Review all findings before deployment</p>
      </div>

      {!atGate && (
        <div className="rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-700 flex items-center gap-2">
          <Loader2 className="w-4 h-4 animate-spin" />
          Pipeline hasn't reached the approval gate yet (current stage: <span className="font-mono">{runData?.stage || 'queued'}</span>).
          You can review the planned summary below, but Approve / Reject will only take effect once the pipeline pauses at the gate.
        </div>
      )}

      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <QuickStat
          label="Security Findings"
          value={String(
            (realSecurity?.fixable ?? 0) + (realSecurity?.unfixable ?? 0) ||
              gate.summaryData.securityFindings,
          )}
        />
        <QuickStat
          label="Fixable / Unfixable"
          value={`${realSecurity?.fixable ?? gate.summaryData.fixesApproved}/${realSecurity?.unfixable ?? 0}`}
        />
        <QuickStat
          label="Compliance"
          value={realSecurity ? (realSecurity.compliance_passed ? 'PASS' : 'FAIL') : gate.summaryData.complianceStatus}
          highlight
        />
        {/* Cost still mock — backend doesn't compute monthly $ yet. */}
        <QuickStat label="Monthly Cost" value={`$${gate.summaryData.costMonthly.toLocaleString()}`} />
      </div>

      <div className="flex gap-1 border-b border-gray-200">
        {tabs.map(tab => (
          <button
            key={tab.id}
            onClick={() => setActiveTab(tab.id)}
            className={`px-4 py-2.5 text-sm font-medium border-b-2 transition-colors flex items-center gap-1.5 ${
              activeTab === tab.id ? 'border-accent text-accent' : 'border-transparent text-muted-foreground hover:text-foreground'
            }`}
          >
            <tab.icon className="w-4 h-4" /> {tab.label}
          </button>
        ))}
      </div>

      <div className="nephele-card">
        {activeTab === 'findings' && (
          <div className="space-y-3">
            <h3 className="font-semibold text-foreground">Security & Compliance Summary</h3>
            <div className="text-sm space-y-2">
              <p className="text-muted-foreground">Total security findings: <span className="text-foreground font-medium">{gate.summaryData.securityFindings}</span></p>
              <p className="text-muted-foreground">Fixable issues remediated: <span className="text-accent font-medium">{gate.summaryData.fixesApproved}</span> / {gate.summaryData.fixableIssues}</p>
              <p className="text-muted-foreground">Compliance status: <span className={`font-medium ${gate.summaryData.complianceStatus === 'PASS' ? 'text-accent' : 'text-red-600'}`}>{gate.summaryData.complianceStatus}</span></p>
            </div>
          </div>
        )}
        {activeTab === 'architecture' && (
          <div className="space-y-3">
            <h3 className="font-semibold text-foreground">Architecture Overview</h3>
            <p className="text-sm text-muted-foreground">
              Primary language: <span className="text-foreground font-medium">{realArch?.primary_language || mockAnalysis.primaryLanguage}</span>
            </p>
            <p className="text-sm text-muted-foreground">
              Architecture: <span className="text-foreground font-medium">{realArch?.architecture_type || mockAnalysis.architectureType}</span>
            </p>
            <p className="text-sm text-muted-foreground">
              Repository: <span className="font-mono text-xs">{runData?.repo_url}</span>
            </p>
          </div>
        )}
        {activeTab === 'cost' && (
          <div className="space-y-3">
            <h3 className="font-semibold text-foreground">Cost Analysis</h3>
            <div className="grid grid-cols-2 gap-4">
              <div className="p-4 rounded-lg bg-gray-50">
                <p className="text-xs text-muted-foreground">Monthly</p>
                <p className="text-2xl font-bold text-foreground">${gate.summaryData.costMonthly.toLocaleString()}</p>
              </div>
              <div className="p-4 rounded-lg bg-gray-50">
                <p className="text-xs text-muted-foreground">Annual</p>
                <p className="text-2xl font-bold text-foreground">${gate.summaryData.costAnnual.toLocaleString()}</p>
              </div>
            </div>
            <p className="text-xs text-muted-foreground italic">Using reserved instances could save ~30% ($372/month)</p>
          </div>
        )}
        {activeTab === 'github' && (
          <div className="space-y-3">
            <h3 className="font-semibold text-foreground">GitHub Integration</h3>
            <div className="space-y-2 text-sm">
              <p className="text-muted-foreground">Branch: <code className="text-accent bg-accent/5 px-1.5 py-0.5 rounded">{gate.githubPRDetails.branch}</code></p>
              <p className="text-muted-foreground">PR: <span className="text-foreground font-medium">{gate.githubPRDetails.prTitle}</span></p>
              <p className="text-muted-foreground">Files: {gate.githubPRDetails.filesChanged} changed · {gate.githubPRDetails.linesAdded} lines added</p>
            </div>
          </div>
        )}
      </div>

      <div className="nephele-card">
        <h3 className="font-semibold text-foreground mb-3 flex items-center gap-2">
          <MessageSquare className="w-4 h-4" /> Comment (optional)
        </h3>
        <textarea
          value={comment}
          onChange={e => setComment(e.target.value)}
          placeholder="Add a comment for the deployment..."
          className="nephele-input w-full h-24 resize-none"
        />
      </div>

      {submitError && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center gap-2">
          <AlertCircle className="w-4 h-4" /> {submitError}
        </div>
      )}

      <div className="flex items-center justify-between">
        <button onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/iac-security`); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">
          Back
        </button>
        <div className="flex gap-3">
          <button
            onClick={() => submitDecision(false)}
            disabled={submitting || !atGate}
            className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-red-500 text-red-600 hover:bg-red-50 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : <X className="w-4 h-4" />} Reject
          </button>
          <button
            onClick={() => setDecision('changes_requested')}
            disabled={submitting || !atGate}
            className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-gray-400 text-gray-600 hover:bg-gray-50 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            title="Backend doesn't support 'request changes' yet — this just marks the local decision."
          >
            <FileText className="w-4 h-4" /> Request Changes
          </button>
          <button
            onClick={() => submitDecision(true)}
            disabled={submitting || !atGate}
            className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Check className="w-4 h-4" />} Approve & Deploy
          </button>
        </div>
      </div>
    </div>
  );
};

const QuickStat: React.FC<{ label: string; value: string; highlight?: boolean }> = ({ label, value, highlight }) => (
  <div className="nephele-card p-4 text-center">
    <p className={`text-xl font-bold ${highlight ? 'text-accent' : 'text-foreground'}`}>{value}</p>
    <p className="text-xs text-muted-foreground mt-1">{label}</p>
  </div>
);

export default PipelineStep6;
