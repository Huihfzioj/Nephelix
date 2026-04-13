import React from 'react';
import { useNavigate } from 'react-router-dom';
import { usePipelineStore } from '../store/pipelineStore';
import { Card } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';

export const DashboardPage: React.FC = () => {
  const navigate = useNavigate();
  const { getAllRuns } = usePipelineStore();
  const runs = getAllRuns();

  const getStatusColor = (status: string) => {
    const colors: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'default'> = {
      completed: 'success',
      failed: 'danger',
      running: 'info',
      pending: 'warning',
      awaiting_approval: 'warning',
    };
    return colors[status] || 'default';
  };

  return (
    <div>
      <div className="mb-8">
        <h1 className="text-4xl font-bold mb-2">Dashboard</h1>
        <p className="text-gray-600">Monitor your pipeline runs and deployments</p>
      </div>

      {runs.length === 0 ? (
        <Card>
          <div className="text-center py-12">
            <p className="text-gray-500 mb-4">No pipeline runs yet</p>
            <Button onClick={() => navigate('/new-deployment')}>Start New Pipeline</Button>
          </div>
        </Card>
      ) : (
        <div className="grid gap-6">
          {runs.map((run) => (
            <Card key={run.run_id} onClick={() => navigate(`/pipeline/${run.run_id}`)}>
              <div className="flex justify-between items-start">
                <div className="flex-1">
                  <h3 className="text-lg font-semibold mb-2">{run.repo_url}</h3>
                  <p className="text-sm text-gray-600 mb-4">Run ID: {run.run_id}</p>
                  <Badge variant={getStatusColor(run.status)}>{run.status.toUpperCase()}</Badge>
                </div>
                <div className="text-right">
                  <p className="text-sm text-gray-500">Current Stage</p>
                  <p className="font-semibold">{run.stage}</p>
                </div>
              </div>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
};

export default DashboardPage;
