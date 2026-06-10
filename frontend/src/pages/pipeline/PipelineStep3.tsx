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
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';
import { usePipelineRun } from '@/hooks/usePipelineRun';
import { apiClient } from '@/api/client';
import type {
  ReportEditsPayload, ServiceEditPayload, ExternalServiceEditPayload,
  IngressRouteEditPayload, WorkloadProfileEditPayload, ExternalSecretPayload,
} from '@/api/client';

// Deployable ServiceKind values offered in the per-service "kind" selector.
// Mirrors the relevant subset of ServiceKind in pipeline_state.py.
const SERVICE_KIND_OPTIONS = [
  'service', 'static_site', 'ssr_app', 'function', 'cron_job',
  'batch_job', 'websocket', 'grpc', 'ml_inference', 'worker',
] as const;

const PipelineStep3: React.FC = () => {
  const navigate = useNavigate();
  const { runId } = useParams<{ runId: string }>();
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
  // Operator-confirmed inferred SaaS (raw_value anchors).  Pre-selected to
  // every detected entry — the operator unticks any false positive before
  // approving; confirmed entries are promoted to external_services.
  const [confirmedSaas, setConfirmedSaas] = useState<Set<string>>(new Set());

  // ── Editable deployment settings (save-on-approve) ───────────────────────
  // The operator can alter the report's key generation fields before
  // approving.  Edits live here until Approve, which sends the minimal diff
  // (report_edits) alongside the approval.  Seeded ONCE from the report so
  // background polling refetches never clobber in-progress edits.
  type SvcEditState = {
    exposed_ports: string;   // comma-separated for input ease
    start_command: string;
    build_command: string;
    kind: string;
  };
  type ScalingState = {
    min_cpu: string; min_memory: string; min_replicas: string;
    enable_hpa: boolean; hpa_min_replicas: string; hpa_max_replicas: string;
    hpa_target_cpu_percent: string; hpa_target_memory_percent: string;
  };
  const [svcEdits, setSvcEdits] = useState<Record<string, SvcEditState>>({});
  const [envBucket, setEnvBucket] = useState<Record<string, 'secret' | 'config'>>({});
  const [extSvcEdits, setExtSvcEdits] = useState<ExternalServiceEditPayload[]>([]);
  const [scaling, setScaling] = useState<ScalingState | null>(null);
  // Editor 1 — ingress route TLS/auth, keyed by `${path} ${service_name}`.
  type IngressEditState = { tls_enabled: boolean; auth_required: boolean };
  const [ingressEdits, setIngressEdits] = useState<Record<string, IngressEditState>>({});
  // Editor 2 — workload sizing, keyed by service_name.
  type WorkloadEditState = { replicas: string; cpu: string; memory: string };
  const [workloadEdits, setWorkloadEdits] = useState<Record<string, WorkloadEditState>>({});
  // Editor 3 — managed-vs-external choice, keyed by data dependency name.
  const [dbModes, setDbModes] = useState<Record<string, 'managed' | 'external'>>({});
  // External-dependency connection strings, keyed by service name → {env_var,value}.
  const [extSecrets, setExtSecrets] = useState<Record<string, { env_var: string; value: string }>>({});
  const editSeededRef = React.useRef(false);

  const ingressKey = (path: string, svc: string) => `${path} ${svc}`;

  // Best-guess the app env var an external dependency's connection string fills,
  // from the report's detected secret env vars (e.g. mongodb → MONGO_URI).
  const guessEnvVar = (subtype: string, type: string): string => {
    const keys = [...(report?.secret_env_vars ?? []), ...(report?.required_env_vars ?? [])];
    const hint = `${subtype} ${type}`.toLowerCase();
    const want = hint.includes('mongo') ? ['MONGO', 'MONGODB']
      : hint.includes('postgres') || hint.includes('sql') ? ['POSTGRES', 'DATABASE', 'PG']
      : hint.includes('redis') ? ['REDIS']
      : ['DATABASE', 'DB'];
    const hit = keys.find((k) => want.some((w) => k.toUpperCase().includes(w))
      && /(URL|URI|DSN|CONNECTION|CONN)/.test(k.toUpperCase()))
      || keys.find((k) => want.some((w) => k.toUpperCase().includes(w)));
    return hit || 'DATABASE_URL';
  };

  useEffect(() => { window.scrollTo(0, 0); }, []);

  // ── Adapt the backend's `architecture_report` (full ArchitectureReport
  // snapshot) into the shape ServiceGraphVisualization + the per-service
  // table expect.  Strict: no mock fallbacks — when the report isn't
  // available we render an explicit waiting/error state instead of
  // showing fake data.
  const report = (runData?.architecture_report ?? null);

  // Pre-select every inferred SaaS once the report arrives (operator
  // unticks false positives).  Keyed off the raw_value set so it only
  // re-seeds when the detected list actually changes.
  const inferredSaas = report?.inferred_saas ?? [];
  const inferredSaasKey = inferredSaas.map((s) => s.raw_value).join('|');
  useEffect(() => {
    if (inferredSaas.length > 0) {
      setConfirmedSaas(new Set(inferredSaas.map((s) => s.raw_value)));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inferredSaasKey]);

  // Seed the edit state ONCE, the first time a report is available.  We
  // intentionally do NOT re-seed on subsequent report changes so that
  // polling refetches don't wipe the operator's in-progress edits (the
  // report is paused/stable at the approval gate anyway).
  useEffect(() => {
    if (!report || editSeededRef.current) return;
    editSeededRef.current = true;
    const seedSvc: Record<string, SvcEditState> = {};
    for (const s of report.services ?? []) {
      seedSvc[s.name] = {
        exposed_ports: (s.exposed_ports ?? []).join(', '),
        start_command: s.start_command ?? '',
        build_command: s.build_command ?? '',
        kind: s.kind ?? 'service',
      };
    }
    setSvcEdits(seedSvc);
    const seedBucket: Record<string, 'secret' | 'config'> = {};
    for (const v of report.secret_env_vars ?? []) seedBucket[v] = 'secret';
    for (const v of report.config_env_vars ?? []) seedBucket[v] = 'config';
    // Ambiguous "review" vars default to secret (matches the backend's
    // fail-safe) until the operator decides.
    for (const v of report.review_env_vars ?? []) {
      if (!(v in seedBucket)) seedBucket[v] = 'secret';
    }
    setEnvBucket(seedBucket);
    setExtSvcEdits((report.external_services ?? []).map((e) => ({
      type: String(e.type), name: e.name, subtype: e.subtype ?? '',
    })));
    // Editor 1 — ingress TLS/auth.
    const seedIngress: Record<string, IngressEditState> = {};
    for (const r of report.ingress_routes ?? []) {
      seedIngress[ingressKey(r.path, r.service_name)] = {
        tls_enabled: Boolean(r.tls_enabled),
        auth_required: Boolean(r.auth_required),
      };
    }
    setIngressEdits(seedIngress);
    // Editor 2 — workload sizing.
    const seedWorkloads: Record<string, WorkloadEditState> = {};
    for (const p of report.services_workload_profiles ?? []) {
      seedWorkloads[p.service_name] = {
        replicas: p.recommended_replicas != null ? String(p.recommended_replicas) : '',
        cpu: p.recommended_cpu ?? '',
        memory: p.recommended_memory ?? '',
      };
    }
    setWorkloadEdits(seedWorkloads);
    // Editor 3 — managed-vs-external per data dependency (default managed).
    const seedModes: Record<string, 'managed' | 'external'> = {};
    const existingModes = (report.data_service_modes ?? {}) as Record<string, string>;
    for (const e of report.external_services ?? []) {
      const m = existingModes[e.name];
      seedModes[e.name] = m === 'external' ? 'external' : 'managed';
    }
    setDbModes(seedModes);
    setScaling({
      min_cpu: report.min_cpu ?? '',
      min_memory: report.min_memory ?? '',
      min_replicas: report.min_replicas != null ? String(report.min_replicas) : '',
      enable_hpa: Boolean(report.enable_hpa),
      hpa_min_replicas: report.hpa_min_replicas != null ? String(report.hpa_min_replicas) : '',
      hpa_max_replicas: report.hpa_max_replicas != null ? String(report.hpa_max_replicas) : '',
      hpa_target_cpu_percent: report.hpa_target_cpu_percent != null ? String(report.hpa_target_cpu_percent) : '',
      hpa_target_memory_percent: report.hpa_target_memory_percent != null ? String(report.hpa_target_memory_percent) : '',
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [report]);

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
  // Step 3 drives BOTH pre-IaC gates in sequence:
  //   1. extraction gate  — verify the extracted facts (architecture_report);
  //      approving applies report_edits + confirmed_saas, then the pipeline
  //      runs cloud_selector + architecture_proposer.
  //   2. architecture gate — approve the proposed deployment design
  //      (proposed_architecture); approving resumes into IaC generation.
  const extractionGate = runData?.status === 'awaiting_extraction_approval'
    && decision === 'pending';
  const architectureGate = runData?.status === 'awaiting_architecture_approval'
    && decision === 'pending';
  const atGate = extractionGate || architectureGate;
  const proposedArchitecture = (runData?.proposed_architecture ?? null) as
    Record<string, unknown> | null;

  // Diff the edit state against the original report → minimal report_edits
  // patch.  Only fields the operator actually changed are included, so
  // untouched deterministic values are never overridden (and keep their
  // provenance).  Returns undefined when nothing changed.
  const buildReportEdits = (): ReportEditsPayload | undefined => {
    if (!report) return undefined;
    const edits: ReportEditsPayload = {};

    // Per-service diffs.
    const svcPatch: ServiceEditPayload[] = [];
    for (const s of report.services ?? []) {
      const e = svcEdits[s.name];
      if (!e) continue;
      const patch: ServiceEditPayload = { name: s.name };
      let dirty = false;
      const portsArr = e.exposed_ports
        .split(',').map((x) => parseInt(x.trim(), 10))
        .filter((n) => !Number.isNaN(n) && n > 0);
      if (JSON.stringify(portsArr) !== JSON.stringify(s.exposed_ports ?? [])) {
        patch.exposed_ports = portsArr; dirty = true;
      }
      if (e.start_command !== (s.start_command ?? '')) {
        patch.start_command = e.start_command; dirty = true;
      }
      if (e.build_command !== (s.build_command ?? '')) {
        patch.build_command = e.build_command; dirty = true;
      }
      if (e.kind !== (s.kind ?? 'service')) {
        patch.kind = e.kind; dirty = true;
      }
      if (dirty) svcPatch.push(patch);
    }
    if (svcPatch.length) edits.services = svcPatch;

    // Env-var classification diff (resolved secret/config lists).
    const newSecret = Object.entries(envBucket)
      .filter(([, b]) => b === 'secret').map(([k]) => k).sort();
    const newConfig = Object.entries(envBucket)
      .filter(([, b]) => b === 'config').map(([k]) => k).sort();
    const origSecret = [...(report.secret_env_vars ?? [])].sort();
    const origConfig = [...(report.config_env_vars ?? [])].sort();
    if (JSON.stringify(newSecret) !== JSON.stringify(origSecret)
        || JSON.stringify(newConfig) !== JSON.stringify(origConfig)) {
      edits.secret_env_vars = newSecret;
      edits.config_env_vars = newConfig;
    }

    // External services diff (full replacement).
    const origExt = (report.external_services ?? []).map((e) => ({
      type: String(e.type), name: e.name, subtype: e.subtype ?? '',
    }));
    if (JSON.stringify(extSvcEdits) !== JSON.stringify(origExt)) {
      edits.external_services = extSvcEdits;
    }

    // Editor 1 — ingress TLS/auth diff (per route).
    const ingressPatch: IngressRouteEditPayload[] = [];
    for (const r of report.ingress_routes ?? []) {
      const e = ingressEdits[ingressKey(r.path, r.service_name)];
      if (!e) continue;
      const patch: IngressRouteEditPayload = { path: r.path, service_name: r.service_name };
      let dirty = false;
      if (e.tls_enabled !== Boolean(r.tls_enabled)) { patch.tls_enabled = e.tls_enabled; dirty = true; }
      if (e.auth_required !== Boolean(r.auth_required)) { patch.auth_required = e.auth_required; dirty = true; }
      if (dirty) ingressPatch.push(patch);
    }
    if (ingressPatch.length) edits.ingress_routes = ingressPatch;

    // Editor 2 — workload sizing diff (per service).
    const workloadPatch: WorkloadProfileEditPayload[] = [];
    for (const p of report.services_workload_profiles ?? []) {
      const e = workloadEdits[p.service_name];
      if (!e) continue;
      const patch: WorkloadProfileEditPayload = { service_name: p.service_name };
      let dirty = false;
      const origRep = p.recommended_replicas != null ? String(p.recommended_replicas) : '';
      if (e.replicas !== origRep && e.replicas !== '') {
        const n = parseInt(e.replicas, 10);
        if (!Number.isNaN(n)) { patch.recommended_replicas = n; dirty = true; }
      }
      if (e.cpu !== (p.recommended_cpu ?? '')) { patch.recommended_cpu = e.cpu; dirty = true; }
      if (e.memory !== (p.recommended_memory ?? '')) { patch.recommended_memory = e.memory; dirty = true; }
      if (dirty) workloadPatch.push(patch);
    }
    if (workloadPatch.length) edits.workload_profiles = workloadPatch;

    // Editor 3 — managed-vs-external choice diff.
    const existingModes = (report.data_service_modes ?? {}) as Record<string, string>;
    const modesPatch: Record<string, string> = {};
    let modesDirty = false;
    for (const [name, mode] of Object.entries(dbModes)) {
      modesPatch[name] = mode;
      const orig = existingModes[name] === 'external' ? 'external' : 'managed';
      if (mode !== orig) modesDirty = true;
    }
    if (modesDirty) edits.data_service_modes = modesPatch;

    // Editor 3 — external dependency connection strings (only for services
    // actually marked external + with a value provided).
    const externalSecrets: ExternalSecretPayload[] = [];
    for (const [name, mode] of Object.entries(dbModes)) {
      if (mode !== 'external') continue;
      const sec = extSecrets[name];
      if (sec && sec.env_var.trim() && sec.value.trim()) {
        externalSecrets.push({ service_name: name, env_var: sec.env_var.trim(), value: sec.value });
      }
    }
    if (externalSecrets.length) edits.external_secrets = externalSecrets;

    // Scaling diffs.
    if (scaling) {
      if (scaling.min_cpu !== (report.min_cpu ?? '')) edits.min_cpu = scaling.min_cpu;
      if (scaling.min_memory !== (report.min_memory ?? '')) edits.min_memory = scaling.min_memory;
      const origMinRep = report.min_replicas != null ? String(report.min_replicas) : '';
      if (scaling.min_replicas !== origMinRep && scaling.min_replicas !== '') {
        edits.min_replicas = parseInt(scaling.min_replicas, 10);
      }
      if (scaling.enable_hpa !== Boolean(report.enable_hpa)) edits.enable_hpa = scaling.enable_hpa;
      const numField = (cur: string, orig: number | undefined): number | undefined => {
        const o = orig != null ? String(orig) : '';
        if (cur !== o && cur !== '') {
          const n = parseInt(cur, 10);
          return Number.isNaN(n) ? undefined : n;
        }
        return undefined;
      };
      const hMin = numField(scaling.hpa_min_replicas, report.hpa_min_replicas);
      if (hMin !== undefined) edits.hpa_min_replicas = hMin;
      const hMax = numField(scaling.hpa_max_replicas, report.hpa_max_replicas);
      if (hMax !== undefined) edits.hpa_max_replicas = hMax;
      const hCpu = numField(scaling.hpa_target_cpu_percent, report.hpa_target_cpu_percent);
      if (hCpu !== undefined) edits.hpa_target_cpu_percent = hCpu;
      const hMem = numField(scaling.hpa_target_memory_percent, report.hpa_target_memory_percent);
      if (hMem !== undefined) edits.hpa_target_memory_percent = hMem;
    }

    return Object.keys(edits).length ? edits : undefined;
  };

  const submitDecision = async (approved: boolean) => {
    if (!runId) return;
    setApprovalError(null);
    setApproving(true);
    try {
      if (extractionGate) {
        // Phase 1: verify the extracted analysis. Edits + confirmed SaaS are
        // applied here, BEFORE cloud selection / proposal.
        await apiClient.approveExtraction(runId, {
          approved,
          comment: '',
          confirmed_saas: approved ? Array.from(confirmedSaas) : [],
          report_edits: approved ? buildReportEdits() : undefined,
        });
        if (approved) {
          // Stay on Step 3 — the pipeline now runs cloud_selector +
          // architecture_proposer and pauses at the architecture gate, which
          // this same step handles (phase 2). Keep `decision` pending so the
          // phase-2 buttons unlock when that gate is reached.
          await refetch();
        } else {
          setDecision('rejected');
          await refetch();
        }
      } else if (architectureGate) {
        // Phase 2: approve the proposed deployment architecture. Edits were
        // already applied at the extraction gate, so this is a plain decision.
        await apiClient.approveArchitecture(runId, { approved, comment: '' });
        setDecision(approved ? 'approved' : 'rejected');
        await refetch();
        if (approved) {
          // Resumes into IaC generation server-side; Step 4 shows the
          // terraform appear as iac_generator finishes.
          navigate(`/pipeline/${runId}/terraform`);
        }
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

          {/* ── Deployment Settings (EDITABLE — saved on Approve) ───────── */}
          {scaling && (
            <div className="nephele-card border-accent/30">
              <h2 className="text-lg font-semibold text-foreground mb-1 flex items-center gap-2">
                <Box className="w-5 h-5 text-accent" /> Deployment Settings
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  editable — changes are applied when you Approve
                </span>
              </h2>

              {/* Per-service overrides */}
              {(report.services ?? []).length > 0 && (
                <div className="mt-4">
                  <h3 className="text-sm font-semibold text-foreground mb-2">Services</h3>
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="border-b border-gray-200">
                          <Th>Service</Th><Th>Ports</Th><Th>Start command</Th>
                          <Th>Build command</Th><Th>Kind</Th>
                        </tr>
                      </thead>
                      <tbody>
                        {(report.services ?? []).map((s) => {
                          const e = svcEdits[s.name];
                          if (!e) return null;
                          const upd = (patch: Partial<SvcEditState>) =>
                            setSvcEdits((prev) => ({ ...prev, [s.name]: { ...prev[s.name], ...patch } }));
                          return (
                            <tr key={s.name} className="border-b border-gray-100">
                              <Td className="font-medium">{s.name}</Td>
                              <Td>
                                <EditInput value={e.exposed_ports} placeholder="8080, 9090"
                                  onChange={(v) => upd({ exposed_ports: v })} className="w-24" />
                              </Td>
                              <Td>
                                <EditInput value={e.start_command} placeholder="—"
                                  onChange={(v) => upd({ start_command: v })} className="w-40" mono />
                              </Td>
                              <Td>
                                <EditInput value={e.build_command} placeholder="—"
                                  onChange={(v) => upd({ build_command: v })} className="w-40" mono />
                              </Td>
                              <Td>
                                <select value={e.kind}
                                  onChange={(ev) => upd({ kind: ev.target.value })}
                                  className="text-sm border border-gray-200 rounded px-2 py-1 bg-white">
                                  {SERVICE_KIND_OPTIONS.map((k) => (
                                    <option key={k} value={k}>{k}</option>
                                  ))}
                                </select>
                              </Td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* Scaling */}
              <div className="mt-5">
                <h3 className="text-sm font-semibold text-foreground mb-2">Scaling</h3>
                <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
                  <LabeledInput label="Min CPU" value={scaling.min_cpu}
                    onChange={(v) => setScaling({ ...scaling, min_cpu: v })} placeholder="0.25" />
                  <LabeledInput label="Min memory" value={scaling.min_memory}
                    onChange={(v) => setScaling({ ...scaling, min_memory: v })} placeholder="256Mi" />
                  <LabeledInput label="Min replicas" value={scaling.min_replicas}
                    onChange={(v) => setScaling({ ...scaling, min_replicas: v })} placeholder="1" />
                </div>
                <label className="flex items-center gap-2 mt-3 text-sm text-foreground cursor-pointer">
                  <input type="checkbox" checked={scaling.enable_hpa}
                    onChange={(ev) => setScaling({ ...scaling, enable_hpa: ev.target.checked })} />
                  Enable autoscaling (HPA)
                </label>
                {scaling.enable_hpa && (
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mt-3">
                    <LabeledInput label="HPA min" value={scaling.hpa_min_replicas}
                      onChange={(v) => setScaling({ ...scaling, hpa_min_replicas: v })} placeholder="1" />
                    <LabeledInput label="HPA max" value={scaling.hpa_max_replicas}
                      onChange={(v) => setScaling({ ...scaling, hpa_max_replicas: v })} placeholder="10" />
                    <LabeledInput label="Target CPU %" value={scaling.hpa_target_cpu_percent}
                      onChange={(v) => setScaling({ ...scaling, hpa_target_cpu_percent: v })} placeholder="80" />
                    <LabeledInput label="Target mem %" value={scaling.hpa_target_memory_percent}
                      onChange={(v) => setScaling({ ...scaling, hpa_target_memory_percent: v })} placeholder="70" />
                  </div>
                )}
              </div>

              {/* Env-var classification */}
              {Object.keys(envBucket).length > 0 && (
                <div className="mt-5">
                  <h3 className="text-sm font-semibold text-foreground mb-1">Environment variables</h3>
                  <p className="text-xs text-muted-foreground mb-2">
                    Classify each variable — Secret → K8s Secret + secret store; Config → ConfigMap.
                  </p>
                  <div className="flex flex-col gap-1.5 max-h-72 overflow-y-auto">
                    {Object.keys(envBucket).sort().map((name) => (
                      <div key={name} className="flex items-center justify-between gap-3 px-3 py-1.5 rounded bg-gray-50 border border-gray-100">
                        <span className="text-sm font-mono text-foreground truncate">{name}</span>
                        <div className="flex rounded overflow-hidden border border-gray-200 shrink-0">
                          {(['secret', 'config'] as const).map((b) => (
                            <button key={b} type="button"
                              onClick={() => setEnvBucket((prev) => ({ ...prev, [name]: b }))}
                              className={`px-3 py-1 text-xs ${
                                envBucket[name] === b
                                  ? (b === 'secret' ? 'bg-red-100 text-red-700' : 'bg-blue-100 text-blue-700')
                                  : 'bg-white text-muted-foreground'
                              }`}>
                              {b}
                            </button>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* External services (add / remove) */}
              <div className="mt-5">
                <div className="flex items-center justify-between mb-2">
                  <h3 className="text-sm font-semibold text-foreground">External services</h3>
                  <button type="button"
                    onClick={() => setExtSvcEdits((prev) => [...prev, { type: 'database', name: '', subtype: '' }])}
                    className="text-xs px-2 py-1 rounded bg-accent/10 text-accent hover:bg-accent/20">
                    + Add
                  </button>
                </div>
                {extSvcEdits.length === 0 && (
                  <p className="text-xs text-muted-foreground">None.</p>
                )}
                <div className="flex flex-col gap-2">
                  {extSvcEdits.map((es, i) => (
                    <div key={i} className="flex items-center gap-2">
                      <select value={es.type}
                        onChange={(ev) => setExtSvcEdits((prev) => prev.map((x, j) => j === i ? { ...x, type: ev.target.value } : x))}
                        className="text-sm border border-gray-200 rounded px-2 py-1 bg-white">
                        {['database', 'cache', 'queue', 'storage', 'email', 'search',
                          'monitoring', 'tracing', 'external_api'].map((t) => (
                          <option key={t} value={t}>{t}</option>
                        ))}
                      </select>
                      <EditInput value={es.name} placeholder="name (e.g. postgres)"
                        onChange={(v) => setExtSvcEdits((prev) => prev.map((x, j) => j === i ? { ...x, name: v } : x))}
                        className="w-36" />
                      <EditInput value={es.subtype ?? ''} placeholder="subtype (e.g. postgres)"
                        onChange={(v) => setExtSvcEdits((prev) => prev.map((x, j) => j === i ? { ...x, subtype: v } : x))}
                        className="w-36" />
                      <button type="button"
                        onClick={() => setExtSvcEdits((prev) => prev.filter((_, j) => j !== i))}
                        className="p-1 text-muted-foreground hover:text-red-600" title="Remove">
                        <X className="w-4 h-4" />
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}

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
                    {report.services_workload_profiles.map(p => {
                      const we = workloadEdits[p.service_name];
                      const editable = extractionGate && we;
                      return (
                      <tr key={p.service_name} className="border-b border-gray-100">
                        <Td className="font-medium">{p.service_name}</Td>
                        <Td>{p.workload_type || '—'}</Td>
                        <Td>
                          {editable ? (
                            <input type="number" min={0}
                              className="w-16 px-2 py-1 border border-gray-300 rounded text-sm"
                              value={we.replicas}
                              onChange={(ev) => setWorkloadEdits((prev) => ({
                                ...prev, [p.service_name]: { ...prev[p.service_name], replicas: ev.target.value },
                              }))} />
                          ) : (p.recommended_replicas ?? '—')}
                        </Td>
                        <Td className="font-mono">
                          {editable ? (
                            <input
                              className="w-20 px-2 py-1 border border-gray-300 rounded text-sm font-mono"
                              value={we.cpu}
                              onChange={(ev) => setWorkloadEdits((prev) => ({
                                ...prev, [p.service_name]: { ...prev[p.service_name], cpu: ev.target.value },
                              }))} />
                          ) : (p.recommended_cpu || '—')}
                        </Td>
                        <Td className="font-mono">
                          {editable ? (
                            <input
                              className="w-20 px-2 py-1 border border-gray-300 rounded text-sm font-mono"
                              value={we.memory}
                              onChange={(ev) => setWorkloadEdits((prev) => ({
                                ...prev, [p.service_name]: { ...prev[p.service_name], memory: ev.target.value },
                              }))} />
                          ) : (p.recommended_memory || '—')}
                        </Td>
                        <Td>{p.estimated_qps ? p.estimated_qps.toFixed(1) : '—'}</Td>
                        <Td>{p.is_hot_path ? <Pill text="hot" tone="warn" /> : '—'}</Td>
                      </tr>
                      );
                    })}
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
                    {report.ingress_routes.map((r, i) => {
                      const k = ingressKey(r.path, r.service_name);
                      const ie = ingressEdits[k];
                      const editable = extractionGate && ie;
                      return (
                      <tr key={i} className="border-b border-gray-100">
                        <Td className="font-mono">{r.path}</Td>
                        <Td>{r.service_name}</Td>
                        <Td>{r.service_port}</Td>
                        <Td>{(r.protocols || []).join(', ')}</Td>
                        <Td>
                          {editable ? (
                            <label className="inline-flex items-center cursor-pointer">
                              <input type="checkbox" className="sr-only peer"
                                checked={ie.tls_enabled}
                                onChange={(ev) => setIngressEdits((prev) => ({
                                  ...prev, [k]: { ...prev[k], tls_enabled: ev.target.checked },
                                }))} />
                              <div className="w-9 h-5 bg-gray-200 peer-checked:bg-accent rounded-full peer peer-checked:after:translate-x-4 after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:rounded-full after:h-4 after:w-4 after:transition-all relative" />
                            </label>
                          ) : (r.tls_enabled ? <Pill text="TLS" tone="ok" /> : '—')}
                        </Td>
                        <Td>
                          {editable ? (
                            <label className="inline-flex items-center cursor-pointer">
                              <input type="checkbox" className="sr-only peer"
                                checked={ie.auth_required}
                                onChange={(ev) => setIngressEdits((prev) => ({
                                  ...prev, [k]: { ...prev[k], auth_required: ev.target.checked },
                                }))} />
                              <div className="w-9 h-5 bg-gray-200 peer-checked:bg-accent rounded-full peer peer-checked:after:translate-x-4 after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:rounded-full after:h-4 after:w-4 after:transition-all relative" />
                            </label>
                          ) : (r.auth_required ? <Pill text="auth" tone="warn" /> : '—')}
                        </Td>
                      </tr>
                      );
                    })}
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
              {extractionGate && (
                <p className="text-xs text-muted-foreground mb-3">
                  Choose per dependency whether the pipeline <strong>provisions a managed
                  cloud service</strong> for it, or keeps it an <strong>external</strong>
                  dependency (only its credentials are wired — nothing is provisioned).
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                {report.external_services.map((e, i) => {
                  const mode = dbModes[e.name] ?? 'managed';
                  return (
                  <div key={i} className="px-3 py-2 rounded-lg bg-gray-50 border border-gray-100">
                    <p className="text-sm font-medium text-foreground">{e.name}</p>
                    <p className="text-xs text-muted-foreground">
                      {e.type}{e.subtype ? ` · ${e.subtype}` : ''}{e.version ? ` · v${e.version}` : ''}
                    </p>
                    {extractionGate ? (
                      <>
                      <div className="mt-2 inline-flex rounded-md border border-gray-200 overflow-hidden text-xs">
                        {(['managed', 'external'] as const).map((m) => (
                          <button
                            key={m}
                            type="button"
                            onClick={() => setDbModes((prev) => {
                              const next = { ...prev, [e.name]: m };
                              // Pre-seed the env-var guess when switching to external.
                              if (m === 'external' && !extSecrets[e.name]) {
                                setExtSecrets((s) => ({
                                  ...s,
                                  [e.name]: { env_var: guessEnvVar(e.subtype || '', String(e.type)), value: '' },
                                }));
                              }
                              return next;
                            })}
                            className={`px-2.5 py-1 transition-colors ${
                              mode === m
                                ? (m === 'managed' ? 'bg-accent text-white' : 'bg-orange-500 text-white')
                                : 'bg-white text-gray-600 hover:bg-gray-50'
                            }`}
                          >
                            {m === 'managed' ? 'Managed' : 'External'}
                          </button>
                        ))}
                      </div>
                      {mode === 'external' && (
                        <div className="mt-2 space-y-1.5 w-72 max-w-full">
                          <input
                            value={extSecrets[e.name]?.env_var ?? ''}
                            onChange={(ev) => setExtSecrets((s) => ({
                              ...s, [e.name]: { env_var: ev.target.value, value: s[e.name]?.value ?? '' },
                            }))}
                            placeholder="App env var (e.g. MONGO_URI)"
                            className="nephele-input w-full text-xs font-mono"
                          />
                          <input
                            type="password"
                            value={extSecrets[e.name]?.value ?? ''}
                            onChange={(ev) => setExtSecrets((s) => ({
                              ...s, [e.name]: { env_var: s[e.name]?.env_var ?? '', value: ev.target.value },
                            }))}
                            placeholder="Connection string (e.g. mongodb+srv://…)"
                            className="nephele-input w-full text-xs font-mono"
                          />
                          <p className="text-[11px] text-muted-foreground">
                            Wired into the app at deploy. Not stored in the DB.
                          </p>
                        </div>
                      )}
                      </>
                    ) : (
                      <p className="text-xs mt-1">
                        <Pill text={mode === 'external' ? 'external' : 'managed'}
                              tone={mode === 'external' ? 'warn' : 'ok'} />
                      </p>
                    )}
                  </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* ── Inferred third-party SaaS (operator confirmation) ──────── */}
          {inferredSaas.length > 0 && (
            <div className="nephele-card">
              <h2 className="text-lg font-semibold text-foreground mb-1 flex items-center gap-2">
                <Cloud className="w-5 h-5 text-accent" /> Detected Third-Party SaaS
              </h2>
              <p className="text-xs text-muted-foreground mb-4">
                Outbound calls we couldn&apos;t map to an internal service, inferred as
                managed SaaS. Confirm the real ones — they&apos;ll be added to external
                services (API-key wiring only, nothing is self-hosted). Untick any
                false positive before approving.
              </p>
              <div className="flex flex-col gap-2">
                {inferredSaas.map((s) => {
                  const checked = confirmedSaas.has(s.raw_value);
                  return (
                    <button
                      type="button"
                      key={s.raw_value}
                      onClick={() => setConfirmedSaas((prev) => {
                        const next = new Set(prev);
                        if (next.has(s.raw_value)) next.delete(s.raw_value);
                        else next.add(s.raw_value);
                        return next;
                      })}
                      className={`flex items-center gap-3 px-3 py-2 rounded-lg border text-left transition-colors ${
                        checked
                          ? 'bg-accent/5 border-accent/40'
                          : 'bg-gray-50 border-gray-100 opacity-70'
                      }`}
                    >
                      <span className={`w-4 h-4 rounded flex items-center justify-center border ${
                        checked ? 'bg-accent border-accent' : 'border-gray-300'
                      }`}>
                        {checked && <Check className="w-3 h-3 text-white" />}
                      </span>
                      <span className="flex-1">
                        <span className="text-sm font-medium text-foreground capitalize">
                          {s.provider || 'unknown'}
                        </span>
                        {s.category && s.category !== 'unknown' && (
                          <span className="text-xs text-muted-foreground"> · {s.category}</span>
                        )}
                        <span className="block text-xs text-muted-foreground font-mono truncate">
                          {s.raw_value}
                        </span>
                      </span>
                      {s.confidence && (
                        <span className={`text-xs px-2 py-0.5 rounded ${
                          s.confidence === 'high' ? 'bg-green-100 text-green-700'
                            : s.confidence === 'medium' ? 'bg-yellow-100 text-yellow-700'
                            : 'bg-gray-100 text-gray-600'
                        }`}>
                          {s.confidence}
                        </span>
                      )}
                    </button>
                  );
                })}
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

          {/* ── Proposed deployment architecture (phase 2) ──────────────── */}
          {proposedArchitecture && (
            <ProposedArchitectureCard arch={proposedArchitecture} />
          )}

          {/* ── Two-phase approval gate UI ───────────────────────────────
              Phase 1 (status === 'awaiting_extraction_approval'): verify the
                extracted facts; Validate applies edits and advances the run.
              Phase 2 (status === 'awaiting_architecture_approval'): approve
                the proposed design; Validate resumes into IaC generation.
              Between/queued: a banner explains the wizard is waiting and the
                buttons stay disabled until a gate is reached. */}
          {!atGate && decision === 'pending' && (
            <div className="nephele-card border-orange-200 bg-orange-50 flex items-start gap-3">
              <Loader2 className="w-5 h-5 text-orange-600 flex-shrink-0 mt-0.5 animate-spin" />
              <div>
                <p className="text-sm font-medium text-orange-700">
                  {proposedArchitecture
                    ? 'Resuming — waiting for the architecture-approval gate'
                    : 'Waiting for the pipeline to reach the extraction-review gate'}
                </p>
                <p className="text-xs text-orange-700 mt-0.5">
                  Current stage: <span className="font-mono">{runData?.stage || 'queued'}</span>.
                  {proposedArchitecture
                    ? <> Once <span className="font-mono">architecture_proposer</span> finishes,
                        Approve / Reject will unlock automatically.</>
                    : <> Once <span className="font-mono">code_intelligence</span> finishes and the
                        sandbox is torn down, Validate / Reject will unlock automatically.</>}
                </p>
              </div>
            </div>
          )}

          {decision === 'rejected' && (
            <div className="nephele-card border-red-200 bg-red-50 flex items-center gap-3">
              <X className="w-5 h-5 text-red-600" />
              <p className="text-sm font-medium text-red-700">
                Rejected — the pipeline run has been cancelled.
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
              <button
                onClick={() => submitDecision(false)}
                disabled={!atGate || approving}
                className="px-6 py-2.5 rounded-full text-sm font-semibold border-2 border-red-500 text-red-600 hover:bg-red-50 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
                title={atGate
                  ? 'Reject and cancel the pipeline'
                  : 'Disabled until the pipeline reaches an approval gate'}
              >
                {approving ? <Loader2 className="w-4 h-4 animate-spin" /> : <X className="w-4 h-4" />} Reject
              </button>
              <button
                onClick={() => submitDecision(true)}
                disabled={!atGate || approving}
                className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
                title={architectureGate
                  ? 'Approve the proposed architecture and resume to IaC generation'
                  : extractionGate
                    ? 'Validate the extracted analysis and propose the architecture'
                    : 'Disabled until the pipeline reaches an approval gate'}
              >
                {approving
                  ? <><Loader2 className="w-4 h-4 animate-spin" /> Submitting…</>
                  : architectureGate
                    ? <><Check className="w-4 h-4" /> Approve & Generate Terraform</>
                    : <><Check className="w-4 h-4" /> Validate Analysis & Propose Architecture</>}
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

// Compact inline text input used across the editable Deployment Settings.
function EditInput({ value, onChange, placeholder, className, mono }: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  className?: string;
  mono?: boolean;
}) {
  return (
    <input
      type="text"
      value={value}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
      className={`text-sm border border-gray-200 rounded px-2 py-1 bg-white focus:outline-none focus:border-accent ${
        mono ? 'font-mono' : ''
      } ${className || ''}`}
    />
  );
}

// Labeled input for the scaling grid.
function LabeledInput({ label, value, onChange, placeholder }: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
}) {
  return (
    <label className="flex flex-col gap-1">
      <span className="text-xs text-muted-foreground">{label}</span>
      <input
        type="text"
        value={value}
        placeholder={placeholder}
        onChange={(e) => onChange(e.target.value)}
        className="text-sm border border-gray-200 rounded px-2 py-1 bg-white focus:outline-none focus:border-accent"
      />
    </label>
  );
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

// Renders the architecture_proposer's frozen DeploymentArchitecture (the
// `proposed_architecture` snapshot) for review at the architecture gate.
function ProposedArchitectureCard({ arch }: { arch: Record<string, unknown> }) {
  const str = (k: string) => (typeof arch[k] === 'string' ? (arch[k] as string) : '');
  const bool = (k: string) => Boolean(arch[k]);
  const dataServices = Array.isArray(arch.data_services)
    ? (arch.data_services as Record<string, unknown>[]) : [];
  const servicePlatforms = (arch.service_platforms && typeof arch.service_platforms === 'object')
    ? (arch.service_platforms as Record<string, string>) : {};
  return (
    <div className="nephele-card border-accent/30">
      <h2 className="text-lg font-semibold text-foreground mb-1 flex items-center gap-2">
        <Cloud className="w-5 h-5 text-accent" /> Proposed Deployment Architecture
        <span className="text-xs font-normal text-muted-foreground ml-1">
          review before generating IaC
        </span>
      </h2>
      <dl className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2 text-sm mt-3">
        {str('cloud') && <KV k="Cloud" v={str('cloud').toUpperCase()} />}
        {str('compute_platform') && <KV k="Compute platform" v={str('compute_platform')} />}
        {str('networking') && (
          <KV k="Networking" v={str('networking') + (str('cidr_block') ? ` (${str('cidr_block')})` : '')} mono />
        )}
        {str('ingress') && <KV k="Ingress" v={str('ingress')} />}
        {str('observability') && <KV k="Observability" v={str('observability')} />}
        {str('pinned_region') && <KV k="Pinned region" v={str('pinned_region')} mono />}
      </dl>
      <div className="flex items-center gap-2 mt-3 flex-wrap">
        {(bool('multi_az') || bool('enforce_multi_az')) && <Pill text="Multi-AZ" tone="ok" />}
        {bool('needs_nat_gateway') && <Pill text="NAT gateway" tone="warn" />}
        {bool('enforce_kms_everywhere') && <Pill text="KMS everywhere" tone="warn" />}
      </div>
      {dataServices.length > 0 && (
        <div className="mt-4">
          <h3 className="text-sm font-semibold text-foreground mb-2">Data services</h3>
          <div className="flex flex-wrap gap-2">
            {dataServices.map((d, i) => (
              <div key={i} className="px-3 py-2 rounded-lg bg-gray-50 border border-gray-100">
                <p className="text-sm font-medium text-foreground">{String(d.name ?? '')}</p>
                <p className="text-xs text-muted-foreground">
                  {[d.kind, d.engine, d.sku].filter(Boolean).join(' · ')}{d.ha ? ' · HA' : ''}
                </p>
              </div>
            ))}
          </div>
        </div>
      )}
      {Object.keys(servicePlatforms).length > 0 && (
        <div className="mt-4">
          <h3 className="text-sm font-semibold text-foreground mb-2">Per-service compute</h3>
          <div className="flex flex-wrap gap-2">
            {Object.entries(servicePlatforms).map(([svc, plat]) => (
              <span key={svc} className="px-2 py-1 rounded text-xs bg-gray-50 border border-gray-100 font-mono">
                {svc} → {plat}
              </span>
            ))}
          </div>
        </div>
      )}
      {str('rationale') && (
        <p className="text-xs text-muted-foreground mt-4 italic">{str('rationale')}</p>
      )}
    </div>
  );
}

export default PipelineStep3;
