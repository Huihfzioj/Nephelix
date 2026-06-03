import React, { useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { usePipeline } from '../hooks/usePipeline';
import { apiClient } from '../api/client';
import { Card } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Spinner } from '../components/ui/Spinner';
import { Modal } from '../components/ui/Modal';

// Mirrors the real LangGraph node order (no qa_testing — that agent was removed).
const STAGES = [
  'setup_sandbox',
  'code_intelligence',
  'source_security_scan',
  'cleanup_sandbox',
  'cloud_selector',
  'architecture_proposer',
  'artifact_generator',
  'iac_generator',
  'iac_security_scan',
  'finops',
  'human_approval',
  'observability',
];

const TERMINAL_STATUSES = ['completed', 'failed', 'blocked'];

export const PipelineStatusPage: React.FC = () => {
  const { runId } = useParams<{ runId: string }>();
  const navigate = useNavigate();
  const { data, loading, error } = usePipeline(runId);
  const [approvalOpen, setApprovalOpen] = useState(false);
  const [approvalComment, setApprovalComment] = useState('');
  // Artifacts for a run that can't be resumed (fetched on demand from blob).
  const [artifacts, setArtifacts] = useState<Record<string, string> | null>(null);
  const [artifactsLoading, setArtifactsLoading] = useState(false);
  const [artifactsError, setArtifactsError] = useState<string | null>(null);

  if (!runId) {
    return <div>Invalid run ID</div>;
  }

  if (loading && !data) {
    return (
      <div className="flex items-center justify-center h-64">
        <Spinner size="lg" />
      </div>
    );
  }

  if (error) {
    return (
      <Card>
        <div className="text-center py-8">
          <p className="text-red-600 mb-4">Error: {error}</p>
          <Button onClick={() => navigate('/dashboard')} variant="secondary">
            Back to Dashboard
          </Button>
        </div>
      </Card>
    );
  }

  if (!data) {
    return <div>No data</div>;
  }

  const getStageStatus = (stage: string) => {
    const stageIndex = STAGES.indexOf(stage);
    const currentIndex = STAGES.indexOf(data.stage);

    if (stageIndex < currentIndex) return 'completed';
    if (stageIndex === currentIndex) return 'running';
    return 'pending';
  };

  const getStageColor = (status: string) => {
    const colors: Record<string, 'success' | 'info' | 'default'> = {
      completed: 'success',
      running: 'info',
      pending: 'default',
    };
    return colors[status] || 'default';
  };

  // A run is "can't resume" when it's non-terminal but the backend reports it
  // isn't resumable (orphaned by a server restart — its checkpoint is gone).
  const isTerminal = TERMINAL_STATUSES.includes(data.status);
  const cantResume = !isTerminal && data.resumable === false;
  const hasArtifacts = (data.artifact_count ?? 0) > 0;

  const loadArtifacts = async () => {
    if (!runId) return;
    setArtifactsLoading(true);
    setArtifactsError(null);
    try {
      const res = await apiClient.getRunArtifacts(runId);
      setArtifacts(res.files);
    } catch (err) {
      setArtifactsError(err instanceof Error ? err.message : 'Failed to load artifacts.');
    } finally {
      setArtifactsLoading(false);
    }
  };

  return (
    <div>
      <div className="mb-8 flex justify-between items-start">
        <div>
          <h1 className="text-4xl font-bold mb-2">Pipeline Run</h1>
          <p className="text-gray-600">Run ID: {runId}</p>
        </div>
        <div className="text-right">
          <Badge variant={data.status === 'completed' ? 'success' : data.status === 'failed' ? 'danger' : 'info'}>
            {data.status.toUpperCase()}
          </Badge>
        </div>
      </div>

      {cantResume && (
        <Card>
          <div className="py-6 text-center space-y-4">
            <p className="text-lg font-semibold text-red-700">This run can&apos;t be resumed</p>
            <p className="text-sm text-gray-600 max-w-lg mx-auto">
              It was left mid-flight by an earlier server session and its in-memory
              state is gone, so the pipeline can&apos;t continue from here
              (last stage: <span className="font-mono">{data.stage}</span>).
            </p>

            {hasArtifacts ? (
              <div className="space-y-3">
                <p className="text-sm text-gray-700">
                  It did generate {data.artifact_count} artifact{data.artifact_count === 1 ? '' : 's'},
                  saved to storage:
                </p>
                {!artifacts && (
                  <Button onClick={loadArtifacts} disabled={artifactsLoading}>
                    {artifactsLoading ? 'Loading…' : 'View saved artifacts'}
                  </Button>
                )}
                {artifactsError && <p className="text-sm text-red-600">{artifactsError}</p>}
                {artifacts && (
                  Object.keys(artifacts).length === 0 ? (
                    <p className="text-sm text-gray-500">No artifact contents found in storage.</p>
                  ) : (
                    <div className="text-left space-y-3 max-h-[60vh] overflow-y-auto">
                      {Object.entries(artifacts).map(([name, content]) => (
                        <div key={name} className="border border-gray-200 rounded-lg overflow-hidden">
                          <div className="px-3 py-2 bg-gray-50 text-xs font-mono text-gray-700">{name}</div>
                          <pre className="p-3 text-xs bg-[#0f2133] text-gray-200 overflow-x-auto"><code>{content}</code></pre>
                        </div>
                      ))}
                    </div>
                  )
                )}
              </div>
            ) : (
              <p className="text-sm text-gray-500">No artifacts were saved for this run.</p>
            )}

            <div>
              <Button variant="secondary" onClick={() => navigate('/dashboard')}>
                Back to Dashboard
              </Button>
            </div>
          </div>
        </Card>
      )}

      {!cantResume && data.architecture && (
        <Card className="mb-6">
          <h2 className="text-2xl font-bold mb-4">Architecture Analysis</h2>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Primary Language</h3>
              <p className="text-lg font-semibold">{String(data.architecture.primary_language ?? '') || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Architecture Type</h3>
              <p className="text-lg font-semibold">{String(data.architecture.architecture_type ?? '') || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Build Tool</h3>
              <p className="text-lg font-semibold">{String(data.architecture.build_tool ?? '') || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Entry Point</h3>
              <p className="text-lg font-semibold">{String(data.architecture.entry_point ?? '') || 'N/A'}</p>
            </div>
          </div>
        </Card>
      )}

      {!cantResume && data.security_summary && (
        <Card className="mb-6">
          <h2 className="text-2xl font-bold mb-4">Security Summary</h2>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <div>
              <p className="text-sm text-gray-600">Critical</p>
              <p className="text-3xl font-bold text-red-600">{String(data.security_summary.critical ?? 0)}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">High</p>
              <p className="text-3xl font-bold text-orange-600">{String(data.security_summary.high ?? 0)}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">Fixable</p>
              <p className="text-3xl font-bold text-yellow-600">{String(data.security_summary.fixable ?? 0)}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">Compliance</p>
              <p className="text-lg font-bold">{data.security_summary.compliance_passed ? '✓ Pass' : '✗ Fail'}</p>
            </div>
          </div>
        </Card>
      )}

      {!cantResume && (
      <Card>
        <h2 className="text-2xl font-bold mb-6">Pipeline Stages</h2>
        <div className="space-y-4">
          {STAGES.map((stage) => {
            const status = getStageStatus(stage);
            return (
              <div key={stage} className="flex items-center gap-4 p-4 bg-gray-50 rounded-lg">
                <div>
                  {status === 'completed' && <span className="text-2xl">✓</span>}
                  {status === 'running' && <Spinner size="sm" />}
                  {status === 'pending' && <span className="text-2xl text-gray-300">○</span>}
                </div>
                <div className="flex-1">
                  <p className="font-semibold capitalize">{stage.replace(/_/g, ' ')}</p>
                </div>
                <Badge variant={getStageColor(status)}>{status}</Badge>
              </div>
            );
          })}
        </div>
      </Card>
      )}

      {!cantResume && data.status === 'awaiting_approval' && (
        <div className="mt-6 flex gap-3">
          <Button onClick={() => setApprovalOpen(true)}>Approve Deployment</Button>
          <Button variant="danger">Reject</Button>
        </div>
      )}

      <Modal isOpen={approvalOpen} onClose={() => setApprovalOpen(false)} title="Approve Deployment">
        <div className="mb-4">
          <label className="block text-sm font-medium text-gray-700 mb-2">Comments</label>
          <textarea
            value={approvalComment}
            onChange={(e) => setApprovalComment(e.target.value)}
            className="w-full px-4 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500"
            rows={4}
          />
        </div>
        <div className="flex gap-2">
          <Button type="submit">Confirm</Button>
          <Button variant="secondary" onClick={() => setApprovalOpen(false)}>
            Cancel
          </Button>
        </div>
      </Modal>
    </div>
  );
};

export default PipelineStatusPage;
