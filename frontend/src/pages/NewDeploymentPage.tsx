import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button } from '../components/ui/Button';
import { Card } from '../components/ui/Card';
import { useStartPipeline } from '../hooks/usePipeline';

export const NewDeploymentPage: React.FC = () => {
  const navigate = useNavigate();
  const [repoUrl, setRepoUrl] = useState('');
  const [cloudProvider, setCloudProvider] = useState('aws');
  const { start, loading, error } = useStartPipeline();

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const runId = await start(repoUrl, cloudProvider);
      navigate(`/pipeline/${runId}`);
    } catch (err) {
      console.error('Failed to start pipeline:', err);
    }
  };

  return (
    <div className="max-w-2xl mx-auto">
      <div className="mb-8">
        <h1 className="text-4xl font-bold mb-2">New Pipeline</h1>
        <p className="text-gray-600">Analyze a GitHub repository and generate infrastructure</p>
      </div>

      <Card>
        <form onSubmit={handleSubmit}>
          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-2">Repository URL</label>
            <input
              type="url"
              value={repoUrl}
              onChange={(e) => setRepoUrl(e.target.value)}
              placeholder="https://github.com/owner/repository"
              className="w-full px-4 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500"
              required
            />
            <p className="text-sm text-gray-500 mt-1">A public GitHub repository URL</p>
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-2">Cloud Provider</label>
            <select
              value={cloudProvider}
              onChange={(e) => setCloudProvider(e.target.value)}
              className="w-full px-4 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              <option value="aws">AWS</option>
              <option value="gcp">Google Cloud</option>
              <option value="azure">Azure</option>
            </select>
          </div>

          {error && <div className="mb-6 p-4 bg-red-50 border border-red-200 rounded-lg text-red-800">{error}</div>}

          <div className="flex gap-4">
            <Button type="submit" loading={loading}>
              Start Pipeline
            </Button>
            <Button variant="secondary" type="button" onClick={() => navigate('/')}>
              Cancel
            </Button>
          </div>
        </form>
      </Card>
    </div>
  );
};

export default NewDeploymentPage;
