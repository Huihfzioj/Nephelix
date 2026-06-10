import React, { useCallback, useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import { apiClient, type ClusterHealth } from '../api/client';
import { Card } from '../components/ui/Card';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Spinner } from '../components/ui/Spinner';
import { usePipelineRun } from '../hooks/usePipelineRun';

const STATUS_VARIANT: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'default'> = {
  live: 'success',
  rolled_back: 'warning',
  failed: 'danger',
  deploying: 'info',
  pending: 'default',
};

const ALERT_COLOR: Record<string, string> = {
  critical: 'text-red-700 bg-red-50 border-red-200',
  warning: 'text-orange-700 bg-orange-50 border-orange-200',
};

export const Observability: React.FC = () => {
  const { runId } = useParams<{ runId: string }>();
  const { data, loading } = usePipelineRun(runId);
  const report = data?.deployment_report ?? null;
  const outputs = report?.outputs ? Object.entries(report.outputs) : [];

  // Live cluster health — seeded from the deploy-time snapshot, refreshable.
  const [health, setHealth] = useState<ClusterHealth | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);

  useEffect(() => {
    if (report?.health_snapshot && !health) setHealth(report.health_snapshot);
  }, [report, health]);

  const refreshHealth = useCallback(async () => {
    if (!runId) return;
    setHealthLoading(true);
    setHealthError(null);
    try {
      setHealth(await apiClient.getDeploymentHealth(runId));
    } catch (err) {
      setHealthError(err instanceof Error ? err.message : 'Failed to fetch health.');
    } finally {
      setHealthLoading(false);
    }
  }, [runId]);

  const canMonitor = report?.status === 'live';
  const summary = health?.summary;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-4xl font-bold mb-2">Observability</h1>
        <p className="text-gray-500">Run ID: {runId}</p>
      </div>

      {!report && loading && (
        <Card>
          <div className="flex items-center gap-3 py-6">
            <Spinner size="md" />
            <p className="text-gray-600">Loading deployment status…</p>
          </div>
        </Card>
      )}

      {!report && !loading && (
        <Card>
          <p className="text-gray-600">
            No deployment yet. The observability stage runs after deploy approval — its
            result (infrastructure applied, app URL, live health) will appear here.
          </p>
        </Card>
      )}

      {report && (
        <>
          <Card>
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-2xl font-bold mb-1">Deployment</h2>
                <p className="text-sm text-gray-500">
                  {report.cloud.toUpperCase()} · {report.applied ? 'applied' : 'not applied'}
                  {report.dry_run ? ' · dry run' : ''} · {report.resources_created} resource(s) ·{' '}
                  {report.duration_seconds}s
                </p>
              </div>
              <Badge variant={STATUS_VARIANT[report.status] ?? 'default'}>
                {report.status.replace(/_/g, ' ').toUpperCase()}
              </Badge>
            </div>
            {report.error && (
              <p className="mt-3 text-sm text-red-600 font-mono break-words">{report.error}</p>
            )}
            {report.app_url && (
              <p className="mt-3 text-sm">
                <span className="text-gray-500">App: </span>
                <a href={report.app_url} target="_blank" rel="noreferrer" className="text-blue-600 hover:underline font-mono">
                  {report.app_url}
                </a>
                <span className={`ml-2 text-xs ${report.app_reachable ? 'text-green-600' : 'text-orange-600'}`}>
                  {report.app_reachable ? '● reachable' : '○ exposing…'}
                </span>
              </p>
            )}
            {report.app_deploy_error && !report.app_url && (
              <p className="mt-2 text-xs text-orange-600 break-words">{report.app_deploy_error}</p>
            )}
          </Card>

          {/* ── Live cluster health ───────────────────────────────────────── */}
          {canMonitor && (
            <Card>
              <div className="flex items-center justify-between mb-4">
                <div>
                  <h2 className="text-xl font-bold">Cluster Health</h2>
                  {health?.captured_at && (
                    <p className="text-xs text-gray-400">
                      as of {new Date(health.captured_at).toLocaleString()}
                    </p>
                  )}
                </div>
                <div className="flex items-center gap-3">
                  {summary && (
                    <Badge variant={summary.healthy ? 'success' : (summary.alerts ? 'warning' : 'default')}>
                      {summary.pods_ready ?? 0}/{summary.pods_total ?? 0} pods ready
                    </Badge>
                  )}
                  <Button variant="secondary" onClick={refreshHealth} disabled={healthLoading}>
                    {healthLoading ? 'Checking…' : 'Refresh'}
                  </Button>
                </div>
              </div>

              {healthError && <p className="text-sm text-red-600 mb-3">{healthError}</p>}
              {health && !health.ok && (
                <p className="text-sm text-orange-600">{health.error || 'Cluster not reachable.'}</p>
              )}
              {!health && !healthLoading && (
                <p className="text-sm text-gray-500">Click Refresh to pull live cluster health.</p>
              )}

              {health?.ok && (
                <div className="space-y-4">
                  {(health.alerts?.length ?? 0) > 0 ? (
                    <div className="space-y-2">
                      {health.alerts!.map((a, i) => (
                        <div key={i} className={`text-sm px-3 py-2 rounded-lg border ${ALERT_COLOR[a.severity] || 'text-gray-700 bg-gray-50 border-gray-200'}`}>
                          <span className="font-semibold uppercase text-xs mr-2">{a.severity}</span>
                          {a.message}
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="text-sm text-green-600">● All workloads healthy — no active alerts.</p>
                  )}

                  {(health.pods?.length ?? 0) > 0 && (
                    <div className="overflow-x-auto">
                      <table className="w-full text-sm">
                        <thead>
                          <tr className="text-left text-gray-400 border-b border-gray-100">
                            <th className="py-1.5 pr-4 font-medium">Pod</th>
                            <th className="py-1.5 pr-4 font-medium">Status</th>
                            <th className="py-1.5 pr-4 font-medium">Ready</th>
                            <th className="py-1.5 pr-4 font-medium">Restarts</th>
                            <th className="py-1.5 pr-4 font-medium">CPU</th>
                            <th className="py-1.5 pr-4 font-medium">Memory</th>
                            <th className="py-1.5 font-medium">Age</th>
                          </tr>
                        </thead>
                        <tbody>
                          {health.pods!.map((p) => (
                            <tr key={p.name} className="border-b border-gray-50">
                              <td className="py-1.5 pr-4 font-mono text-gray-800">{p.name}</td>
                              <td className="py-1.5 pr-4">{p.phase}</td>
                              <td className="py-1.5 pr-4">
                                <span className={p.ready ? 'text-green-600' : 'text-orange-600'}>
                                  {p.ready ? '●' : '○'}
                                </span>
                              </td>
                              <td className={`py-1.5 pr-4 ${p.restarts >= 5 ? 'text-orange-600 font-semibold' : 'text-gray-600'}`}>
                                {p.restarts}
                              </td>
                              <td className="py-1.5 pr-4 text-gray-600">{p.cpu || '—'}</td>
                              <td className="py-1.5 pr-4 text-gray-600">{p.memory || '—'}</td>
                              <td className="py-1.5 text-gray-500">{p.age || '—'}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {(health.nodes?.length ?? 0) > 0 && (
                    <p className="text-xs text-gray-500">
                      Nodes: {summary?.nodes_ready ?? 0}/{summary?.nodes_total ?? 0} ready
                    </p>
                  )}

                  {(health.warnings?.length ?? 0) > 0 && (
                    <details className="text-xs">
                      <summary className="text-gray-500 cursor-pointer">
                        {health.warnings!.length} recent warning event(s)
                      </summary>
                      <ul className="mt-2 space-y-1 text-gray-600 font-mono">
                        {health.warnings!.map((w, i) => <li key={i} className="break-words">{w}</li>)}
                      </ul>
                    </details>
                  )}
                </div>
              )}
            </Card>
          )}

          {outputs.length > 0 && (
            <Card>
              <h2 className="text-xl font-bold mb-4">Outputs</h2>
              <div className="space-y-2">
                {outputs.map(([k, v]) => (
                  <div key={k} className="flex items-start justify-between gap-3 py-2 border-b border-gray-100 last:border-0 text-sm">
                    <span className="font-mono text-gray-500">{k}</span>
                    <span className="font-mono text-gray-900 break-all text-right">{String(v)}</span>
                  </div>
                ))}
              </div>
            </Card>
          )}

          {report.events.length > 0 && (
            <Card>
              <h2 className="text-xl font-bold mb-4">Timeline</h2>
              <ol className="space-y-2">
                {report.events.map((e, i) => (
                  <li key={i} className="flex items-start gap-3 text-sm">
                    <span className="font-mono text-xs text-gray-400 whitespace-nowrap mt-0.5">
                      {e.ts.slice(11, 19)}
                    </span>
                    <span className="font-medium text-gray-800">{e.kind.replace(/_/g, ' ')}</span>
                    {e.detail && <span className="text-gray-500">— {e.detail}</span>}
                  </li>
                ))}
              </ol>
            </Card>
          )}
        </>
      )}
    </div>
  );
};

export default Observability;
