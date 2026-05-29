import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  AlertCircle, Box, Check, Cloud, Database, FileCode, Flag,
  Globe, HardDrive, Key, List, Loader2, Lock, Network, Package, Server,
  Shield, ShieldAlert, Variable, Workflow, X,
} from 'lucide-react';
import { ServiceGraphVisualization } from '@/components/graphs/ServiceGraphVisualization';
import { useAppStore } from '@/store/appStore';
import { StatusBadge } from '@/components/shared/StatusBadge';
import { useToast } from '@/hooks/use-toast';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import { usePipelineRun } from '@/hooks/usePipelineRun';
import { apiClient } from '@/api/client';

const PipelineStep3: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
  const { toast } = useToast();
  const { data: runData, loading: runLoading, error: runError, refetch } = usePipelineRun(runId);
  const { setSelectedService, showExternalServices, setShowExternalServices } = useAppStore();
  const [showSandboxDestruction, setShowSandboxDestruction] = useState(false);
  const [sandboxPhase, setSandboxPhase] = useState<'destroying' | 'complete'>('destroying');
  const [approving, setApproving] = useState(false);
  const [approvalError, setApprovalError] = useState<string | null>(null);
  // Local copy so the user can see their own decision reflected
  // immediately, before the next polling tick catches up.
  const [decision, setDecision] = useState<'pending' | 'approved' | 'rejected'>('pending');
  // Dependencies pagination — the list can be hundreds of rows on a real
  // repo; we render it at the bottom and only show one page at a time.
  const DEPS_PAGE_SIZE = 30;
  const [depPage, setDepPage] = useState(0);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // ── Adapt the backend's `architecture_report` (full ArchitectureReport
  // snapshot) into the shape ServiceGraphVisualization + the per-service
  // table expect.  Strict: no mock fallbacks — when the report isn't
  // available we render an explicit waiting/error state instead of
  // showing fake data.
  const report = (runData?.architecture_report ?? null);

  const analysis = useMemo(() => {
    if (!report) return null;

    const repoName = runData?.repo_url
      ? runData.repo_url.replace(/^https?:\/\/github\.com\//, '').replace(/\.git$/, '')
      : (report as { repository_name?: string }).repository_name || 'repository';

    // ── Real services from architecture_report.services + external_services
    type Criticality = 'low' | 'medium' | 'high';
    const inferCriticality = (
      portCount: number, edgeFanIn: number,
    ): Criticality => {
      if (edgeFanIn >= 3 || portCount >= 2) return 'high';
      if (edgeFanIn >= 1) return 'medium';
      return 'low';
    };

    // Fan-in count per service (from architecture_report.services_edges)
    // so a "criticality" label can be derived without server help.
    const fanInByName = new Map<string, number>();
    for (const e of (report.services_edges || [])) {
      fanInByName.set(e.service_to, (fanInByName.get(e.service_to) || 0) + 1);
    }

    const services = [
      ...(report.services || []).map((s) => {
        const ports = s.exposed_ports || [];
        return {
          id: s.name,
          name: s.name,
          language: s.language || '',
          framework: s.framework || '',
          type: 'service' as const,
          exposedPorts: ports,
          criticality: inferCriticality(ports.length, fanInByName.get(s.name) || 0),
          cpu: '—',          // backend doesn't expose per-service cpu in the report
          memory: '—',       // same — workload_profiles carry this; not always serialised
          status: 'running' as const,
        };
      }),
      ...(report.external_services || []).map((ext) => {
        // ServiceGraphVisualization's `Service.serviceType` only accepts
        // {database, cache, queue, storage} — narrow our richer backend
        // vocabulary (email, search, monitoring, tracing) into the
        // closest visual analogue so the graph still renders.
        const _rawType = (ext.type || '').toLowerCase();
        type GraphServiceType = 'database' | 'cache' | 'queue' | 'storage';
        const mapToGraphType: Record<string, GraphServiceType> = {
          database:   'database',
          cache:      'cache',
          queue:      'queue',
          storage:    'storage',
          search:     'database',     // search engines (Elastic, OpenSearch) — DB-shaped
          monitoring: 'storage',      // metric stores — storage-shaped on the graph
          tracing:    'storage',
          email:      'queue',        // outbound mail provider — queue-shaped
        };
        const serviceType: GraphServiceType = mapToGraphType[_rawType] || 'database';
        return {
          id: ext.name,
          name: ext.name,
          language: '',
          framework: '',
          type: 'external' as const,
          serviceType,
          criticality: 'medium' as const,
          version: ext.version || ext.subtype || '',
        };
      }),
    ];

    const edges = (report.services_edges || []).map((e, i) => ({
      id: `e${i + 1}`,
      source: e.service_from,
      target: e.service_to,
      protocol: (e.protocol || 'http') as 'http' | 'grpc' | 'database' | 'redis',
      frequencyPerSec: e.frequency_per_sec || 0,
      dataSizeKb: (e as { data_size_kb?: number }).data_size_kb || 0,
      isCritical: Boolean(e.is_critical),
    }));

    const frameworksDetected = report.frameworks
      ? Object.entries(report.frameworks).map(([name, version]) => ({
          name, version: String(version),
        }))
      : [];

    // Dependencies — the backend serialises EITHER:
    //   * nested by ecosystem: { python: { flask: "1.0" }, javascript: { react: "18" } }
    //   * flat fallback:       { flask: "1.0", react: "18", … }
    // Flatten both shapes into a single list, keeping the ecosystem as the
    // displayed "language" tag when present.
    type DepRow = { name: string; version: string; type: 'runtime'; language: string };
    const dependencies: DepRow[] = [];
    for (const [key, value] of Object.entries(report.dependencies || {})) {
      if (typeof value === 'string') {
        // Flat case: key=pkg, value=version
        dependencies.push({
          name: key,
          version: value,
          type: 'runtime',
          language: report.primary_language || '',
        });
      } else if (value && typeof value === 'object') {
        // Nested case: key=ecosystem, value={pkg: version}
        for (const [pkg, ver] of Object.entries(value)) {
          dependencies.push({
            name: pkg,
            version: typeof ver === 'string' ? ver : '',
            type: 'runtime',
            language: key,
          });
        }
      }
    }

    return {
      repositoryName: repoName,
      repositoryUrl: runData?.repo_url || '',
      primaryLanguage: report.primary_language || '',
      architectureType: report.architecture_type || 'unknown',
      frameworksDetected,
      scanCompletion: 100,
      services,
      edges,
      dependencies,
    };
  }, [report, runData?.repo_url]);

  // Strict: Step 3's main content only renders when the full architecture
  // report is available — otherwise we render a clear waiting / error
  // banner so the user knows the data isn't ready yet (no placeholders).
  const showContent = analysis !== null;
  // True iff the backend has paused at the architecture-approval gate.
  // Step 3's Approve / Reject buttons only act when this is true.
  const atGate = runData?.status === 'awaiting_architecture_approval'
    && decision === 'pending';

  const submitDecision = async (approved: boolean) => {
    if (!runId) return;
    setApprovalError(null);
    setApproving(true);
    try {
      await apiClient.approveArchitecture(runId, { approved, comment: '' });
      setDecision(approved ? 'approved' : 'rejected');
      await refetch();
      if (approved) {
        // Tail pipeline (artifact_generator → finops) resumes server-side;
        // navigate to Step 4 where the user will see the terraform appear
        // as iac_generator finishes.
        navigate(`/pipeline/${runId}/terraform`);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to submit decision.';
      setApprovalError(msg);
    } finally {
      setApproving(false);
    }
  };

  useEffect(() => {
    if (!showContent) return;
    const t1 = setTimeout(() => setShowSandboxDestruction(true), 1500);
    const t2 = setTimeout(() => setSandboxPhase('complete'), 3000);
    const t3 = setTimeout(() => setShowSandboxDestruction(false), 4500);
    return () => { clearTimeout(t1); clearTimeout(t2); clearTimeout(t3); };
  }, [showContent]);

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

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-foreground">Code Architecture Analysis</h1>
          <p className="text-sm text-muted-foreground mt-1">Review and validate the extracted microservices architecture</p>
        </div>
        {!showContent && (
          <div className="flex items-center gap-2">
            <Loader2 className="w-4 h-4 animate-spin text-accent" />
            <span className="text-xs text-muted-foreground">Analyzing architecture...</span>
          </div>
        )}
      </div>

      {showSandboxDestruction && (
        <SandboxAnimation phase={sandboxPhase} message="Finalizing analysis and destroying sandbox..." />
      )}

      {!showContent && (
        <div className="flex flex-col items-center justify-center py-20 space-y-4">
          {runData?.status === 'failed' ? (
            <>
              <AlertCircle className="w-10 h-10 text-red-500" />
              <div className="text-center">
                <p className="text-lg font-semibold text-foreground">Architecture report unavailable</p>
                <p className="text-sm text-muted-foreground mt-1">
                  Pipeline failed before producing the report.
                </p>
                {runData?.error && (
                  <p className="text-xs text-red-600 mt-2 max-w-md mx-auto">
                    Error: {runData.error}
                  </p>
                )}
              </div>
            </>
          ) : (
            <>
              <Loader2 className="w-8 h-8 text-accent animate-spin" />
              <div className="text-center">
                <p className="text-lg font-semibold text-foreground">
                  Waiting for the full architecture report
                </p>
              </div>
            </>
          )}
        </div>
      )}

      {/* `report` is non-null whenever showContent is true (showContent
          === analysis !== null, and `analysis` only resolves when report
          is set), but TypeScript can't follow that across useMemo.
          The `&& report` is redundant at runtime, REQUIRED for narrowing. */}
      {showContent && report && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
            {[
              { label: 'Repository', value: analysis.repositoryName },
              { label: 'Language', value: analysis.primaryLanguage },
              { label: 'Architecture', value: analysis.architectureType },
              { label: 'Services', value: String(analysis.services.length) },
              { label: 'Dependencies', value: String(analysis.dependencies.length) },
            ].map(s => (
              <div key={s.label} className="nephele-card p-3">
                <p className="text-xs text-muted-foreground">{s.label}</p>
                <p className="text-sm font-semibold text-foreground mt-0.5">{s.value}</p>
              </div>
            ))}
          </div>

          <div className="flex gap-2 flex-wrap">
            {analysis.frameworksDetected.map(f => (
              <span key={f.name} className="nephele-badge bg-accent/10 text-accent">{f.name} {f.version}</span>
            ))}
          </div>

          <div className="nephele-card" style={{ height: 540 }}>
            <div className="flex items-center justify-between mb-3">
              <h2 className="text-lg font-semibold text-foreground flex items-center gap-2">
                <Network className="w-5 h-5 text-accent" /> Service Architecture
              </h2>
              <button
                onClick={() => setShowExternalServices(!showExternalServices)}
                className={`text-xs px-3 py-1.5 rounded-lg transition-colors ${showExternalServices ? 'bg-accent/10 text-accent' : 'bg-gray-100 text-gray-600'}`}
              >
                {showExternalServices ? 'Hide' : 'Show'} External Services
              </button>
            </div>
            <div style={{ height: 460 }}>
              <ServiceGraphVisualization
                services={showExternalServices ? analysis.services : analysis.services.filter(s => s.type === 'service')}
                edges={analysis.edges}
              />
            </div>
          </div>

          <div className="nephele-card">
            <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
              <List className="w-5 h-5 text-accent" /> Services
            </h2>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-gray-200">
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Name</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Language</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Framework</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">CPU</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Memory</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Criticality</th>
                  </tr>
                </thead>
                <tbody>
                  {analysis.services.filter(s => s.type === 'service').map(s => (
                    <tr key={s.id} className="border-b border-gray-100 hover:bg-gray-50 cursor-pointer" onClick={() => setSelectedService(s)}>
                      <td className="py-2.5 px-3 font-medium text-foreground">{s.name}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.language}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.framework}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.cpu}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.memory}</td>
                      <td className="py-2.5 px-3">
                        <StatusBadge variant={s.criticality === 'high' ? 'failed' : s.criticality === 'medium' ? 'running' : 'completed'} label={s.criticality} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          {/* ── Container & Build ──────────────────────────────────────── */}
          {(report.has_dockerfile || report.dockerfile_path || report.base_image
            || report.container_registry || report.start_command
            || report.build_command || report.build_output_dir) && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Box className="w-5 h-5 text-accent" /> Container & Build
              </h2>
              <dl className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2 text-sm">
                {report.dockerfile_path && (
                  <KV k="Dockerfile" v={report.dockerfile_path} mono />
                )}
                {report.base_image && <KV k="Base image" v={report.base_image} mono />}
                {report.container_registry && (
                  <KV k="Container registry" v={report.container_registry} mono />
                )}
                {report.compose_path && <KV k="Compose file" v={report.compose_path} mono />}
                {report.entry_point && <KV k="Entry point" v={report.entry_point} mono />}
                {report.start_command && <KV k="Start command" v={report.start_command} mono />}
                {report.build_command && <KV k="Build command" v={report.build_command} mono />}
                {report.build_output_dir && (
                  <KV k="Build output dir" v={report.build_output_dir} mono />
                )}
                {report.health_endpoint && (
                  <KV k="Health endpoint" v={report.health_endpoint} mono />
                )}
                {typeof report.health_port === 'number' && report.health_port > 0 && (
                  <KV k="Health port" v={String(report.health_port)} mono />
                )}
                {report.exposed_ports && report.exposed_ports.length > 0 && (
                  <KV k="Exposed ports" v={report.exposed_ports.join(', ')} mono />
                )}
                {report.build_tool && <KV k="Build tool" v={report.build_tool} />}
                <div className="flex items-center gap-2 col-span-full mt-2 flex-wrap">
                  {report.has_dockerfile && <Pill text="Dockerfile" tone="ok" />}
                  {report.has_compose && <Pill text="docker-compose" tone="ok" />}
                  {report.has_helm_chart && <Pill text="Helm chart" tone="ok" />}
                  {report.has_terraform && <Pill text="Terraform" tone="ok" />}
                </div>
              </dl>
            </div>
          )}

          {/* ── Environment variables ──────────────────────────────────── */}
          {(report.required_env_vars?.length || report.secret_env_vars?.length
            || report.config_env_vars?.length || report.review_env_vars?.length) ? (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Variable className="w-5 h-5 text-accent" /> Environment Variables
              </h2>
              <div className="space-y-4">
                {report.secret_env_vars && report.secret_env_vars.length > 0 && (
                  <EnvVarRow icon={<Lock className="w-4 h-4 text-red-600" />}
                             label="Secret" tone="red"
                             vars={report.secret_env_vars} />
                )}
                {report.config_env_vars && report.config_env_vars.length > 0 && (
                  <EnvVarRow icon={<FileCode className="w-4 h-4 text-blue-600" />}
                             label="Config" tone="blue"
                             vars={report.config_env_vars} />
                )}
                {report.required_env_vars && report.required_env_vars.length > 0
                  && (report.required_env_vars.length
                       !== ((report.secret_env_vars?.length || 0)
                            + (report.config_env_vars?.length || 0))) && (
                  <EnvVarRow icon={<Variable className="w-4 h-4 text-foreground" />}
                             label="Required (all)" tone="grey"
                             vars={report.required_env_vars} />
                )}
                {report.review_env_vars && report.review_env_vars.length > 0 && (
                  <EnvVarRow icon={<AlertCircle className="w-4 h-4 text-orange-600" />}
                             label="Needs review" tone="orange"
                             vars={report.review_env_vars} />
                )}
              </div>
            </div>
          ) : null}

          {/* ── Workload profiles (per-service sizing recommendations) ─── */}
          {report.services_workload_profiles && report.services_workload_profiles.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Server className="w-5 h-5 text-accent" /> Workload Profiles
              </h2>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-gray-200">
                      <Th>Service</Th><Th>Type</Th><Th>Replicas</Th>
                      <Th>CPU</Th><Th>Memory</Th><Th>QPS</Th><Th>Hot path</Th>
                    </tr>
                  </thead>
                  <tbody>
                    {report.services_workload_profiles.map(p => (
                      <tr key={p.service_name} className="border-b border-gray-100">
                        <Td className="font-medium">{p.service_name}</Td>
                        <Td>{p.workload_type || '—'}</Td>
                        <Td>{p.recommended_replicas ?? '—'}</Td>
                        <Td className="font-mono">{p.recommended_cpu || '—'}</Td>
                        <Td className="font-mono">{p.recommended_memory || '—'}</Td>
                        <Td>{p.estimated_qps ? p.estimated_qps.toFixed(1) : '—'}</Td>
                        <Td>{p.is_hot_path ? <Pill text="hot" tone="warn" /> : '—'}</Td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* ── Ingress routes ─────────────────────────────────────────── */}
          {report.ingress_routes && report.ingress_routes.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Globe className="w-5 h-5 text-accent" /> Ingress Routes
              </h2>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-gray-200">
                      <Th>Path</Th><Th>Service</Th><Th>Port</Th>
                      <Th>Protocols</Th><Th>TLS</Th><Th>Auth</Th>
                    </tr>
                  </thead>
                  <tbody>
                    {report.ingress_routes.map((r, i) => (
                      <tr key={i} className="border-b border-gray-100">
                        <Td className="font-mono">{r.path}</Td>
                        <Td>{r.service_name}</Td>
                        <Td>{r.service_port}</Td>
                        <Td>{(r.protocols || []).join(', ')}</Td>
                        <Td>{r.tls_enabled ? <Pill text="TLS" tone="ok" /> : '—'}</Td>
                        <Td>{r.auth_required ? <Pill text="auth" tone="warn" /> : '—'}</Td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* ── HTTP route table (registered server endpoints) ──────────── */}
          {report.route_table && report.route_table.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Network className="w-5 h-5 text-accent" /> Detected HTTP Routes
                <span className="text-sm font-normal text-muted-foreground">
                  ({report.route_table.filter(r => r.registered !== false).length})
                </span>
              </h2>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2 max-h-96 overflow-y-auto">
                {report.route_table.filter(r => r.registered !== false).map((r, i) => (
                  <div key={i} className="p-2 rounded bg-gray-50 border border-gray-100">
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-semibold uppercase text-accent">
                        {r.method || 'ANY'}
                      </span>
                      <span className="text-sm font-mono text-foreground truncate" title={r.path}>{r.path}</span>
                      {r.is_health && <Pill text="health" tone="ok" />}
                    </div>
                    <p className="text-xs text-muted-foreground mt-0.5">{r.service_name}</p>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* ── Storage volumes / PVC specs ────────────────────────────── */}
          {report.storage_specs && report.storage_specs.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <HardDrive className="w-5 h-5 text-accent" /> Persistent Storage
              </h2>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-gray-200">
                      <Th>Service</Th><Th>Mount path</Th><Th>Size</Th>
                      <Th>Class</Th><Th>Access</Th><Th>Retain</Th>
                    </tr>
                  </thead>
                  <tbody>
                    {report.storage_specs.map((s, i) => (
                      <tr key={i} className="border-b border-gray-100">
                        <Td>{s.service_name}</Td>
                        <Td className="font-mono">{s.mount_path}</Td>
                        <Td>{s.size || '—'}</Td>
                        <Td>{s.storage_class || '—'}</Td>
                        <Td>{s.access_mode || '—'}</Td>
                        <Td>{s.retention_on_delete ? 'yes' : 'no'}</Td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* ── External services ──────────────────────────────────────── */}
          {report.external_services && report.external_services.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Database className="w-5 h-5 text-accent" /> External Services
              </h2>
              <div className="flex flex-wrap gap-2">
                {report.external_services.map((e, i) => (
                  <div key={i} className="px-3 py-2 rounded-lg bg-gray-50 border border-gray-100">
                    <p className="text-sm font-medium text-foreground">{e.name}</p>
                    <p className="text-xs text-muted-foreground">
                      {e.type}{e.subtype ? ` · ${e.subtype}` : ''}{e.version ? ` · v${e.version}` : ''}
                    </p>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* ── CI/CD ─────────────────────────────────────────────────── */}
          {(report.ci_cd_platform || report.ci_cd_config_path) && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-3 flex items-center gap-2">
                <Workflow className="w-5 h-5 text-accent" /> CI / CD
              </h2>
              <dl className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2 text-sm">
                {report.ci_cd_platform && <KV k="Platform" v={report.ci_cd_platform} />}
                {report.ci_cd_config_path && <KV k="Config" v={report.ci_cd_config_path} mono />}
                {report.deployment_target && <KV k="Target" v={report.deployment_target} />}
              </dl>
            </div>
          )}

          {/* ── Phase-2 detected cloud signals ────────────────────────── */}
          {((report.required_cloud_resources?.length || 0) +
            (report.domain_requirements?.length || 0) +
            (report.observability_backends?.length || 0) +
            (report.auth_providers?.length || 0) +
            (report.feature_flag_backends?.length || 0) +
            (report.workflows?.length || 0) +
            (report.data_integrations?.length || 0) +
            (report.compliance_signals?.pii_detected ? 1 : 0) +
            (report.secrets_backend && report.secrets_backend !== 'none' ? 1 : 0)) > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
                <Cloud className="w-5 h-5 text-accent" /> Detected Cloud Signals
              </h2>
              <div className="space-y-4">
                {report.required_cloud_resources && report.required_cloud_resources.length > 0 && (
                  <SignalSection
                    icon={<Database className="w-4 h-4 text-accent" />}
                    title="Required cloud resources"
                    items={report.required_cloud_resources.map(r => (
                      `${r.kind}${r.name ? `: ${r.name}` : ''}` +
                      (r.used_by_services?.length ? ` — used by ${r.used_by_services.join(', ')}` : '')
                    ))}
                  />
                )}
                {report.domain_requirements && report.domain_requirements.length > 0 && (
                  <SignalSection
                    icon={<Globe className="w-4 h-4 text-accent" />}
                    title="Custom domains"
                    items={report.domain_requirements.map(d =>
                      `${d.host}${d.needs_tls ? ' (TLS)' : ''}` +
                      (d.sources?.length ? ` — ${d.sources.join(', ')}` : '')
                    )}
                  />
                )}
                {report.observability_backends && report.observability_backends.length > 0 && (
                  <SignalSection
                    icon={<Shield className="w-4 h-4 text-accent" />}
                    title="Observability backends"
                    items={report.observability_backends.map(b => {
                      const flags: string[] = [];
                      if (b.needs_collector) flags.push('needs collector');
                      if (b.needs_sidecar) flags.push('needs sidecar');
                      return `${b.kind}${flags.length ? ` (${flags.join(', ')})` : ''}`;
                    })}
                  />
                )}
                {report.auth_providers && report.auth_providers.length > 0 && (
                  <SignalSection
                    icon={<Key className="w-4 h-4 text-accent" />}
                    title="Auth providers"
                    items={report.auth_providers.map(a =>
                      `${a.provider}${a.is_cloud_native ? ' (cloud-native)' : ''}`
                    )}
                  />
                )}
                {report.feature_flag_backends && report.feature_flag_backends.length > 0 && (
                  <SignalSection
                    icon={<Flag className="w-4 h-4 text-accent" />}
                    title="Feature-flag backends"
                    items={report.feature_flag_backends.map(f =>
                      `${f.provider}${f.needs_relay ? ' (needs relay)' : ''}`
                    )}
                  />
                )}
                {report.secrets_backend && report.secrets_backend !== 'none' && (
                  <SignalSection
                    icon={<Lock className="w-4 h-4 text-accent" />}
                    title="Secrets backend"
                    items={[report.secrets_backend]}
                  />
                )}
                {report.workflows && report.workflows.length > 0 && (
                  <SignalSection
                    icon={<Workflow className="w-4 h-4 text-accent" />}
                    title="Workflows"
                    items={report.workflows.map(w => `${w.kind} · ${w.name} (${w.file})`)}
                  />
                )}
                {report.data_integrations && report.data_integrations.length > 0 && (
                  <SignalSection
                    icon={<Database className="w-4 h-4 text-accent" />}
                    title="Data integrations"
                    items={report.data_integrations.map(d =>
                      `${d.kind}${d.requires_provisioning ? ' (needs provisioning)' : ''}`
                    )}
                  />
                )}
                {report.compliance_signals && (report.compliance_signals.pii_detected
                  || report.compliance_signals.hipaa_indicated
                  || (report.compliance_signals.region_pins?.length || 0) > 0) && (
                  <SignalSection
                    icon={<ShieldAlert className="w-4 h-4 text-red-600" />}
                    title="Compliance signals"
                    tone="red"
                    items={[
                      report.compliance_signals.pii_detected
                        ? `PII detected: ${(report.compliance_signals.pii_fields || []).join(', ')}`
                        : '',
                      report.compliance_signals.hipaa_indicated ? 'HIPAA indicators present' : '',
                      (report.compliance_signals.region_pins?.length || 0) > 0
                        ? `Region pins: ${report.compliance_signals.region_pins!.join(', ')}`
                        : '',
                    ].filter(Boolean)}
                  />
                )}
              </div>
            </div>
          )}

          {/* ── Dependencies (paginated, moved to bottom: large but low-
              priority next to architecture/runtime signals above) ─────── */}
          <div className="nephele-card">
            <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
              <Package className="w-5 h-5 text-accent" />
              Dependencies <span className="text-sm font-normal text-muted-foreground">({analysis.dependencies.length})</span>
            </h2>
            {analysis.dependencies.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                No dependencies extracted from the report.
              </p>
            ) : (() => {
              const total = analysis.dependencies.length;
              const pageCount = Math.max(1, Math.ceil(total / DEPS_PAGE_SIZE));
              const page = Math.min(depPage, pageCount - 1);
              const start = page * DEPS_PAGE_SIZE;
              const slice = analysis.dependencies.slice(start, start + DEPS_PAGE_SIZE);
              return (
                <>
                  <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2">
                    {slice.map((d, i) => (
                      <div key={`${d.language}:${d.name}:${start + i}`} className="p-3 rounded-lg bg-gray-50 border border-gray-100">
                        <p className="text-sm font-medium text-foreground truncate" title={d.name}>{d.name}</p>
                        <p className="text-xs text-muted-foreground truncate">{d.version || '—'}</p>
                        {d.language && (
                          <p className="text-[10px] uppercase tracking-wide text-muted-foreground/70 mt-1">{d.language}</p>
                        )}
                      </div>
                    ))}
                  </div>
                  <div className="mt-4 flex items-center justify-between text-sm">
                    <span className="text-muted-foreground">
                      Showing {start + 1}–{Math.min(start + DEPS_PAGE_SIZE, total)} of {total}
                    </span>
                    <div className="flex gap-2">
                      <button
                        onClick={() => setDepPage(p => Math.max(0, p - 1))}
                        disabled={page === 0}
                        className="px-3 py-1.5 rounded-md border border-gray-200 text-foreground hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      >Previous</button>
                      <span className="px-2 py-1.5 text-muted-foreground">
                        Page {page + 1} / {pageCount}
                      </span>
                      <button
                        onClick={() => setDepPage(p => Math.min(pageCount - 1, p + 1))}
                        disabled={page >= pageCount - 1}
                        className="px-3 py-1.5 rounded-md border border-gray-200 text-foreground hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      >Next</button>
                    </div>
                  </div>
                </>
              );
            })()}
          </div>

          {/* ── Architecture-approval gate UI ────────────────────────────
              At the gate (status === 'awaiting_architecture_approval'):
                • Buttons are enabled — Validate kicks off the tail
                  pipeline server-side and navigates to Step 4.
              Pipeline not at the gate yet:
                • Banner explains the wizard is waiting for the pipeline
                  to reach the gate, and buttons stay disabled. */}
          {!atGate && decision === 'pending' && runData?.status !== 'awaiting_architecture_approval' && (
            <div className="nephele-card border-orange-200 bg-orange-50 flex items-start gap-3">
              <Loader2 className="w-5 h-5 text-orange-600 flex-shrink-0 mt-0.5 animate-spin" />
              <div>
                <p className="text-sm font-medium text-orange-700">
                  Waiting for the pipeline to reach the architecture-approval gate
                </p>
                <p className="text-xs text-orange-700 mt-0.5">
                  Current stage: <span className="font-mono">{runData?.stage || 'queued'}</span>.
                  Once <span className="font-mono">architecture_proposer</span> finishes the pipeline
                  pauses here; Validate / Reject will unlock automatically.
                </p>
              </div>
            </div>
          )}

          {decision === 'rejected' && (
            <div className="nephele-card border-red-200 bg-red-50 flex items-center gap-3">
              <X className="w-5 h-5 text-red-600" />
              <p className="text-sm font-medium text-red-700">
                Architecture rejected — the pipeline run has been cancelled.
              </p>
            </div>
          )}

          {approvalError && (
            <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center gap-2">
              <AlertCircle className="w-4 h-4" /> {approvalError}
            </div>
          )}

          <div className="flex items-center justify-between">
            <button onClick={() => { window.scrollTo(0, 0); navigate(`/pipeline/${runId}/source-analysis`); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">Back</button>
            <div className="flex gap-3">
              <button onClick={() => toast({ title: 'Edit Services', description: 'Service editor coming soon!' })} className="px-6 py-2.5 rounded-lg text-sm font-medium border border-blue-400 text-blue-500 hover:bg-blue-50 transition-colors">Edit Services</button>
              <button
                onClick={() => submitDecision(false)}
                disabled={!atGate || approving}
                className="px-6 py-2.5 rounded-full text-sm font-semibold border-2 border-red-500 text-red-600 hover:bg-red-50 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
                title={atGate
                  ? 'Reject the proposed architecture and cancel the pipeline'
                  : 'Disabled until the pipeline reaches the architecture-approval gate'}
              >
                {approving ? <Loader2 className="w-4 h-4 animate-spin" /> : <X className="w-4 h-4" />} Reject
              </button>
              <button
                onClick={() => submitDecision(true)}
                disabled={!atGate || approving}
                className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
                title={atGate
                  ? 'Validate the architecture and resume to IaC generation'
                  : 'Disabled until the pipeline reaches the architecture-approval gate'}
              >
                {approving
                  ? <><Loader2 className="w-4 h-4 animate-spin" /> Validating…</>
                  : <><Check className="w-4 h-4" /> Validate & Generate Terraform</>}
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
};

// ── Small presentational helpers used by the new sections above ────────────
// IMPORTANT: declared with `function` (not `const`) so they're hoisted —
// the main PipelineStep3 component renders them in JSX above this point.

function KV({ k, v, mono }: { k: string; v: React.ReactNode; mono?: boolean }) {
  return (
    <div className="flex flex-col">
      <dt className="text-xs uppercase tracking-wide text-muted-foreground">{k}</dt>
      <dd className={`text-sm text-foreground ${mono ? 'font-mono break-all' : ''}`}>{v}</dd>
    </div>
  );
}

function Pill({ text, tone = 'grey' }: { text: string; tone?: 'ok' | 'warn' | 'red' | 'grey' }) {
  const cls =
    tone === 'ok'   ? 'bg-accent/10 text-accent border-accent/20'
  : tone === 'warn' ? 'bg-orange-100 text-orange-700 border-orange-200'
  : tone === 'red'  ? 'bg-red-100 text-red-700 border-red-200'
  :                   'bg-gray-100 text-gray-700 border-gray-200';
  return (
    <span className={`px-2 py-0.5 rounded-full text-xs font-medium border ${cls}`}>
      {text}
    </span>
  );
}

function Th({ children }: { children: React.ReactNode }) {
  return <th className="text-left py-2 px-3 font-semibold text-foreground">{children}</th>;
}

function Td({ children, className }: { children: React.ReactNode; className?: string }) {
  return <td className={`py-2 px-3 text-muted-foreground ${className || ''}`}>{children}</td>;
}

function EnvVarRow({ icon, label, tone, vars }: {
  icon: React.ReactNode;
  label: string;
  tone: 'red' | 'blue' | 'grey' | 'orange';
  vars: string[];
}) {
  const chip =
    tone === 'red'    ? 'bg-red-50 text-red-700 border-red-200'
  : tone === 'blue'   ? 'bg-blue-50 text-blue-700 border-blue-200'
  : tone === 'orange' ? 'bg-orange-50 text-orange-700 border-orange-200'
  :                     'bg-gray-50 text-foreground border-gray-200';
  return (
    <div>
      <div className="flex items-center gap-2 mb-2">
        {icon}
        <p className="text-sm font-medium text-foreground">
          {label} <span className="text-muted-foreground">({vars.length})</span>
        </p>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {vars.map(v => (
          <span key={v} className={`px-2 py-1 rounded text-xs font-mono border ${chip}`}>
            {v}
          </span>
        ))}
      </div>
    </div>
  );
}

function SignalSection({ icon, title, items, tone }: {
  icon: React.ReactNode;
  title: string;
  items: string[];
  tone?: 'red';
}) {
  return (
    <div>
      <div className="flex items-center gap-2 mb-1">
        {icon}
        <p className={`text-sm font-medium ${tone === 'red' ? 'text-red-700' : 'text-foreground'}`}>
          {title} <span className="text-muted-foreground">({items.length})</span>
        </p>
      </div>
      <ul className="text-xs text-muted-foreground list-disc list-inside space-y-0.5">
        {items.map((it, i) => <li key={i} className="font-mono">{it}</li>)}
      </ul>
    </div>
  );
}

export default PipelineStep3;
