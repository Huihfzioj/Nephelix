import React, { useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { usePipeline } from '../hooks/usePipeline';
import { Card } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Spinner } from '../components/ui/Spinner';
import { Modal } from '../components/ui/Modal';

const STAGES = [
  'setup_sandbox',
  'code_intelligence',
  'qa_testing',
  'source_security_scan',
  'cleanup_sandbox',
  'cloud_selector',
  'iac_generator',
  'iac_security_scan',
  'human_approval',
  'observability',
  'finops',
];

export const PipelineStatusPage: React.FC = () => {
  const { runId } = useParams<{ runId: string }>();
  const navigate = useNavigate();
  const { data, loading, error } = usePipeline(runId);
  const [approvalOpen, setApprovalOpen] = useState(false);
  const [approvalComment, setApprovalComment] = useState('');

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
          <Button onClick={() => navigate('/')} variant="secondary">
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

      {data.architecture && (
        <Card className="mb-6">
          <h2 className="text-2xl font-bold mb-4">Architecture Analysis</h2>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Primary Language</h3>
              <p className="text-lg font-semibold">{data.architecture.primary_language || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Architecture Type</h3>
              <p className="text-lg font-semibold">{data.architecture.architecture_type || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Build Tool</h3>
              <p className="text-lg font-semibold">{data.architecture.build_tool || 'N/A'}</p>
            </div>
            <div>
              <h3 className="text-sm font-medium text-gray-700 mb-2">Entry Point</h3>
              <p className="text-lg font-semibold">{data.architecture.entry_point || 'N/A'}</p>
            </div>
          </div>
        </Card>
      )}

      {data.security_summary && (
        <Card className="mb-6">
          <h2 className="text-2xl font-bold mb-4">Security Summary</h2>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <div>
              <p className="text-sm text-gray-600">Critical</p>
              <p className="text-3xl font-bold text-red-600">{data.security_summary.critical}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">High</p>
              <p className="text-3xl font-bold text-orange-600">{data.security_summary.high}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">Fixable</p>
              <p className="text-3xl font-bold text-yellow-600">{data.security_summary.fixable}</p>
            </div>
            <div>
              <p className="text-sm text-gray-600">Compliance</p>
              <p className="text-lg font-bold">{data.security_summary.compliance_passed ? '✓ Pass' : '✗ Fail'}</p>
            </div>
          </div>
        </Card>
      )}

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

      {data.status === 'awaiting_approval' && (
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
