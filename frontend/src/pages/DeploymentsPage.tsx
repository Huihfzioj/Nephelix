import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiClient, type PipelineRunSummary } from '../api/client';
import { getAuthIds } from '../api/policyApi';
import { Card } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Spinner } from '../components/ui/Spinner';
import { Modal } from '../components/ui/Modal';

const STATUS_VARIANT: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'default'> = {
  live: 'success',
  destroying: 'info',
  rolled_back: 'warning',
  failed: 'danger',
};

const STATUS_LABEL: Record<string, string> = {
  live: 'Live',
  destroying: 'Destroying…',
  rolled_back: 'Rolled back',
  failed: 'Failed',
};

const DeploymentsPage: React.FC = () => {
  const navigate = useNavigate();
  const { userId, orgId } = getAuthIds();
  const [deployments, setDeployments] = useState<PipelineRunSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmRun, setConfirmRun] = useState<PipelineRunSummary | null>(null);
  const [destroying, setDestroying] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const pollRef = useRef<number | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await apiClient.listDeployments({ userId, orgId });
      setDeployments(res.runs);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load deployments.');
    }
  }, [userId, orgId]);

  useEffect(() => {
    load();
    // Poll so a teardown's destroying → rolled_back transition shows up.
    pollRef.current = window.setInterval(load, 5000);
    return () => { if (pollRef.current) window.clearInterval(pollRef.current); };
  }, [load]);

  const doDestroy = async () => {
    if (!confirmRun) return;
    setDestroying(true);
    setActionError(null);
    try {
      await apiClient.destroyDeployment(confirmRun.run_id);
      setConfirmRun(null);
      await load();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to start teardown.');
    } finally {
      setDestroying(false);
    }
  };

  const live = (deployments ?? []).filter((d) => d.deployment_status === 'live');

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-4xl font-bold mb-2">Deployments</h1>
        <p className="text-gray-600">
          Runs that applied real infrastructure. Their Terraform state is persisted, so
          you can review or tear them down here.
        </p>
      </div>

      {error && (
        <Card>
          <p className="text-red-600">{error}</p>
        </Card>
      )}

      {!deployments && !error && (
        <Card>
          <div className="flex items-center gap-3 py-6">
            <Spinner size="md" />
            <p className="text-gray-600">Loading deployments…</p>
          </div>
        </Card>
      )}

      {deployments && deployments.length === 0 && (
        <Card>
          <div className="text-center py-12">
            <p className="text-gray-500 font-medium">No deployments yet</p>
            <p className="text-sm text-gray-400 mt-1">
              Start a pipeline with deployment enabled and approve at the deploy gate.
            </p>
            <Button className="mt-4" onClick={() => navigate('/pipeline/start')}>
              New Pipeline
            </Button>
          </div>
        </Card>
      )}

      {deployments && deployments.length > 0 && (
        <Card>
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-xl font-bold">Infrastructure ({live.length} live)</h2>
          </div>
          <div className="space-y-2">
            {deployments.map((d) => {
              const status = d.deployment_status ?? 'unknown';
              return (
                <div
                  key={d.run_id}
                  className="flex items-center justify-between gap-4 px-4 py-3 rounded-lg border border-gray-100 hover:bg-gray-50 transition-colors"
                >
                  <div className="min-w-0">
                    <p className="font-semibold text-gray-900 truncate">{d.repository_name || d.repo_url}</p>
                    <p className="text-xs text-gray-400 truncate font-mono">
                      {d.cloud_provider?.toUpperCase()} · {d.run_id}
                      {d.updated_at ? ` · ${new Date(d.updated_at).toLocaleString()}` : ''}
                    </p>
                    {d.deployment_error && (
                      <p className="text-xs text-red-600 mt-1 break-words">
                        Last teardown failed: {d.deployment_error}
                      </p>
                    )}
                  </div>
                  <div className="flex items-center gap-3 flex-shrink-0">
                    <Badge variant={STATUS_VARIANT[status] ?? 'default'}>
                      {status === 'destroying' && <Spinner size="sm" className="mr-1.5 inline-block align-middle" />}
                      {STATUS_LABEL[status] ?? status}
                    </Badge>
                    <Button variant="secondary" onClick={() => navigate(`/observability/${d.run_id}`)}>
                      View
                    </Button>
                    {(status === 'live' || status === 'failed') && (
                      <Button variant="danger" onClick={() => setConfirmRun(d)}>
                        Destroy
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </Card>
      )}

      <Modal
        isOpen={confirmRun !== null}
        onClose={() => !destroying && setConfirmRun(null)}
        title="Destroy infrastructure?"
      >
        <p className="text-sm text-gray-700 mb-2">
          This runs <span className="font-mono">terraform destroy</span> against the persisted
          state for{' '}
          <span className="font-semibold">{confirmRun?.repository_name || confirmRun?.run_id}</span>,
          permanently deleting every resource it created in your cloud account.
        </p>
        <p className="text-xs text-gray-500 mb-4">This cannot be undone.</p>
        {actionError && <p className="text-sm text-red-600 mb-3">{actionError}</p>}
        <div className="flex gap-2 justify-end">
          <Button variant="secondary" onClick={() => setConfirmRun(null)} disabled={destroying}>
            Cancel
          </Button>
          <Button variant="danger" onClick={doDestroy} disabled={destroying}>
            {destroying ? 'Starting…' : 'Destroy'}
          </Button>
        </div>
      </Modal>
    </div>
  );
};

export default DeploymentsPage;
