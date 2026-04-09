import React from 'react';
import { useParams } from 'react-router-dom';
import { Card } from '../components/ui/Card';

export const CostDashboard: React.FC = () => {
  const { runId } = useParams<{ runId: string }>();

  return (
    <div>
      <h1 className="text-4xl font-bold mb-2">CostDashboard</h1>
      <Card>
        <p className="text-gray-600">Run ID: {runId}</p>
        <p className="text-gray-500 mt-4">Coming soon...</p>
      </Card>
    </div>
  );
};

export default CostDashboard;
