import { useEffect, useState, useCallback } from 'react';
import { apiClient, PipelineStatusResponse } from '../api/client';
import { usePipelineStore } from '../store/pipelineStore';
import { PipelineRun, DeploymentStatus } from '../types/index';

export const usePipeline = (runId: string | undefined) => {
  const [data, setData] = useState<PipelineStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { updateRun } = usePipelineStore();

  const fetchStatus = useCallback(async () => {
    if (!runId) return;
    
    setLoading(true);
    try {
      const response = await apiClient.getPipelineStatus(runId);
      setData(response);
      setError(null);

      // Update store
      updateRun(runId, {
        status: response.status as DeploymentStatus,
        stage: response.stage,
        architecture: response.architecture,
        security_summary: response.security_summary,
        error: response.error,
      });
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : 'Failed to fetch pipeline status';
      setError(errorMsg);
    } finally {
      setLoading(false);
    }
  }, [runId, updateRun]);

  useEffect(() => {
    fetchStatus();
    const interval = setInterval(fetchStatus, 2000);
    return () => clearInterval(interval);
  }, [fetchStatus]);

  return { data, loading, error, refetch: fetchStatus };
};

export const useStartPipeline = () => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { addRun } = usePipelineStore();

  const start = useCallback(
    async (repoUrl: string, cloudProvider = 'aws') => {
      setLoading(true);
      setError(null);

      try {
        const response = await apiClient.startPipeline(repoUrl, cloudProvider);
        const run: PipelineRun = {
          run_id: response.run_id,
          repo_url: repoUrl,
          status: response.status as DeploymentStatus,
          stage: 'queued',
        };
        addRun(run);
        return response.run_id;
      } catch (err) {
        const errorMsg = err instanceof Error ? err.message : 'Failed to start pipeline';
        setError(errorMsg);
        throw err;
      } finally {
        setLoading(false);
      }
    },
    [addRun]
  );

  return { start, loading, error };
};
