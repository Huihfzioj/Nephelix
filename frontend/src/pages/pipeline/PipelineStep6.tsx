import React, { useState, useEffect } from 'react';
import { mockApprovalGate, mockAnalysis } from '@/data/mockData';
import { useNavigate } from 'react-router-dom';
import { Check, X, MessageSquare, Shield, DollarSign, GitPullRequest, Network, FileText } from 'lucide-react';

const tabs = [
  { id: 'findings', label: 'Findings', icon: Shield },
  { id: 'architecture', label: 'Architecture', icon: Network },
  { id: 'cost', label: 'Cost', icon: DollarSign },
  { id: 'github', label: 'GitHub PR', icon: GitPullRequest },
];

const PipelineStep6: React.FC = () => {
  const navigate = useNavigate();
  const gate = mockApprovalGate;
  const [activeTab, setActiveTab] = useState('findings');
  const [comment, setComment] = useState('');
  const [decision, setDecision] = useState<'pending' | 'approved' | 'rejected' | 'changes_requested'>('pending');

  useEffect(() => { window.scrollTo(0, 0); }, []);

  if (decision === 'approved') {
    return (
      <div className="max-w-2xl mx-auto text-center py-20">
        <div className="w-16 h-16 rounded-full bg-accent/10 flex items-center justify-center mx-auto mb-4">
          <Check className="w-8 h-8 text-accent" />
        </div>
        <h1 className="text-2xl font-bold text-foreground mb-2">Pipeline Approved</h1>
        <p className="text-muted-foreground mb-6">Infrastructure deployment is starting...</p>
        <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/deployment'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold">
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

      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <QuickStat label="Security Findings" value={String(gate.summaryData.securityFindings)} />
        <QuickStat label="Fixes Applied" value={`${gate.summaryData.fixesApproved}/${gate.summaryData.fixableIssues}`} />
        <QuickStat label="Compliance" value={gate.summaryData.complianceStatus} highlight />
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
            <p className="text-sm text-muted-foreground">{mockAnalysis.services.filter((s: { type: string }) => s.type === 'service').length} microservices · {mockAnalysis.services.filter((s: { type: string }) => s.type === 'external').length} external services</p>
            <p className="text-sm text-muted-foreground">Primary language: {mockAnalysis.primaryLanguage}</p>
            <p className="text-sm text-muted-foreground">Architecture: {mockAnalysis.architectureType}</p>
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

      <div className="flex items-center justify-between">
        <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/iac-security'); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">
          Back
        </button>
        <div className="flex gap-3">
          <button
            onClick={() => setDecision('rejected')}
            className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-red-500 text-red-600 hover:bg-red-50 transition-colors flex items-center gap-2"
          >
            <X className="w-4 h-4" /> Reject
          </button>
          <button
            onClick={() => setDecision('changes_requested')}
            className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-gray-400 text-gray-600 hover:bg-gray-50 transition-colors flex items-center gap-2"
          >
            <FileText className="w-4 h-4" /> Request Changes
          </button>
          <button
            onClick={() => setDecision('approved')}
            className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2"
          >
            <Check className="w-4 h-4" /> Approve & Deploy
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
