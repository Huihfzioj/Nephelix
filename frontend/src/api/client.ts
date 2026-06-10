import axios, { AxiosInstance } from 'axios';

const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

export interface PipelineResponse {
  run_id: string;
  status: string;
  message: string;
}

// A persisted pipeline run as returned by GET /pipeline/runs — drives the
// dashboard's run list (survives page refresh / backend restart).
export interface PipelineRunSummary {
  run_id: string;
  repo_url: string;
  repository_name: string;
  status: string;
  stage: string;
  progress: number;
  cloud_provider: string;
  org_id?: string | null;
  user_id: string;
  cost_estimate?: number | null;
  error?: string | null;
  artifacts_blob_prefix?: string | null;
  artifact_count: number;
  // Deploy outcome (null = never deployed):
  //   live | destroying | rolled_back | failed | dry_run
  deployment_status?: string | null;
  state_backend_ref?: string | null;
  deployment_error?: string | null;   // last deploy/teardown failure reason
  created_at?: string | null;
  updated_at?: string | null;
  completed_at?: string | null;
}

export interface PipelineRunListResponse {
  total: number;
  runs: PipelineRunSummary[];
}

export interface DestroyDeploymentResponse {
  run_id: string;
  status: string;
  message: string;
}

export interface PipelineStatusResponse {
  run_id: string;
  // The repo the run is analysing — exposed so per-step views can resume
  // purely from the run_id in the URL (no need to re-pass the URL through
  // wizard state).
  repo_url?: string | null;
  // status vocabulary:
  //   pending / running / completed / failed / blocked
  //   awaiting_security_approval     — source-security compliance FAILED; the
  //                                    user overrides (continue) or blocks
  //   awaiting_extraction_approval   — paused after code_intelligence (verify
  //                                    extracted facts) BEFORE cloud/proposal
  //   awaiting_architecture_approval — paused after architecture_proposer
  //   awaiting_approval               — paused at human_approval gate (post-IaC)
  status: string;
  stage: string;
  // Legacy summary (kept for back-compat with code that only consumed
  // primary_language/frameworks/architecture_type/exposed_ports).
  architecture?: Record<string, unknown>;
  // Full serialised ArchitectureReport — services, edges, dependencies,
  // external services, route table, etc.  Step 3 of the wizard uses this
  // to render the real topology.
  architecture_report?: ArchitectureReportPayload | null;
  security_summary?: Record<string, unknown>;
  // Findings the pipeline's `source_security_scan` node produced. Step 2
  // of the wizard renders these instead of firing a separate scan.
  source_audit_report?: AuditReportPayload | null;
  // Findings the pipeline's `iac_security_scan` / `security_compliance`
  // node produced. Step 5 renders these.
  iac_audit_report?: AuditReportPayload | null;
  // Security→generation remediation passes so far (0 = first audit). Lets the
  // wizard show the loop is actively remediating, not stuck.
  iac_security_retries?: number;
  // The architecture_proposer's frozen DeploymentArchitecture.  Lets
  // Step 3 of the wizard render the locked decisions for user review.
  proposed_architecture?: Record<string, unknown> | null;
  // The observability/deploy stage outcome (terraform apply / dry-run /
  // rollback). Drives Step 8 + the ObservabilityPage. Null until the
  // observability node runs.
  deployment_report?: DeploymentReportPayload | null;
  // FinOps outputs (produced by the finops node, just BEFORE the deploy gate):
  // `iac_cost_estimate` is the Infracost breakdown of the generated Terraform
  // (projected monthly cost, diff vs last run, budget status, top cost drivers,
  // recommendations, markdown report). `finops_reports` is best-effort current
  // spend on connected accounts. Step 6 renders these to inform the deploy
  // decision.
  iac_cost_estimate?: Record<string, unknown> | null;
  finops_reports?: Record<string, unknown>[] | null;
  // False for an ORPHANED run (left non-terminal by a previous server session
  // whose in-memory checkpoint is gone) — it can be viewed but not continued.
  resumable?: boolean;
  // Generated artifacts persisted to blob storage (shown even when the run
  // can't be resumed). `artifact_count > 0` ⇒ fetch them via getRunArtifacts.
  artifact_count?: number;
  artifacts_blob_prefix?: string | null;
  error?: string;
}

export interface RunArtifactsResponse {
  run_id: string;
  files: Record<string, string>;
  count: number;
}

/** Pydantic-serialised `ArchitectureReport`. */
export interface ArchitectureReportPayload {
  // Stack
  languages?: string[];
  primary_language?: string;
  frameworks?: Record<string, string>;
  package_managers?: Record<string, string>;
  runtime_versions?: Record<string, string>;
  architecture_type?: string;
  build_tool?: string;

  // Topology
  services?: ArchitectureServicePayload[];
  services_edges?: ArchitectureEdgePayload[];
  services_workload_profiles?: ArchitectureWorkloadProfilePayload[];
  external_services?: ArchitectureExternalServicePayload[];
  messaging_topology?: Array<Record<string, unknown>>;

  // Advisory: outbound calls a static analyzer couldn't map to an
  // internal service, LLM-classified as managed third-party SaaS
  // (Stripe/OpenAI/…).  Surfaced for operator confirmation in the
  // review step; confirmed entries are promoted to external_services.
  inferred_saas?: ArchitectureInferredSaaSPayload[];

  // Dependencies — backend serialises EITHER:
  //   * nested by ecosystem: { python: { flask: "1.0" }, javascript: { react: "18" } }
  //   * flat fallback:       { flask: "1.0", react: "18", … }
  dependencies?: Record<string, string | Record<string, string>>;

  // Env vars
  required_env_vars?: string[];
  secret_env_vars?: string[];
  config_env_vars?: string[];
  review_env_vars?: string[];

  // HTTP / routes / ingress
  route_table?: ArchitectureRoutePayload[];
  ingress_routes?: ArchitectureIngressRoutePayload[];

  // Storage / config / network primitives
  storage_specs?: ArchitectureStorageSpecPayload[];
  config_specs?: Array<Record<string, unknown>>;
  volume_mounts?: string[];

  // Container / build
  exposed_ports?: number[];
  has_dockerfile?: boolean;
  has_compose?: boolean;
  has_helm_chart?: boolean;
  has_terraform?: boolean;
  base_image?: string;
  dockerfile_path?: string;
  compose_path?: string;
  container_registry?: string;
  entry_point?: string;
  start_command?: string;
  build_command?: string;
  build_output_dir?: string;
  health_endpoint?: string | null;
  health_port?: number;

  // CI/CD
  ci_cd_platform?: string;
  ci_cd_config_path?: string;
  deployment_target?: string;

  // Scaling
  enable_hpa?: boolean;
  hpa_min_replicas?: number;
  hpa_max_replicas?: number;
  hpa_target_cpu_percent?: number;
  hpa_target_memory_percent?: number;
  min_replicas?: number;
  min_cpu?: string;
  min_memory?: string;

  // Phase-2 detections (every resolver's output)
  required_cloud_resources?: ArchitectureCloudResourcePayload[];
  domain_requirements?: ArchitectureDomainPayload[];
  observability_backends?: ArchitectureObservabilityBackendPayload[];
  auth_providers?: ArchitectureAuthProviderPayload[];
  feature_flag_backends?: ArchitectureFeatureFlagBackendPayload[];
  workflows?: ArchitectureWorkflowPayload[];
  data_integrations?: ArchitectureDataIntegrationPayload[];
  secrets_backend?: string;
  compliance_signals?: ArchitectureComplianceSignalsPayload;

  // Catch-all so we tolerate fields the backend adds later.
  [key: string]: unknown;
}

export interface ArchitectureWorkloadProfilePayload {
  service_name: string;
  workload_type?: string;
  estimated_qps?: number;
  in_degree?: number;
  out_degree?: number;
  criticality_score?: number;
  is_bottleneck?: boolean;
  is_hot_path?: boolean;
  recommended_replicas?: number;
  recommended_cpu?: string;
  recommended_memory?: string;
  notes?: string;
}

export interface ArchitectureRoutePayload {
  service_name: string;
  method?: string;
  path: string;
  file?: string;
  line?: number;
  is_health?: boolean;
  registered?: boolean;
}

export interface ArchitectureIngressRoutePayload {
  path: string;
  service_name: string;
  service_port: number;
  protocols?: string[];
  tls_enabled?: boolean;
  auth_required?: boolean;
}

export interface ArchitectureStorageSpecPayload {
  service_name: string;
  mount_path: string;
  size?: string;
  storage_class?: string;
  access_mode?: string;
  retention_on_delete?: boolean;
}

export interface ArchitectureCloudResourcePayload {
  kind: string;
  name: string;
  used_by_services?: string[];
  iam_actions?: string[];
  properties?: Record<string, string>;
  references?: Array<Record<string, unknown>>;
}

export interface ArchitectureDomainPayload {
  host: string;
  sources?: string[];
  needs_tls?: boolean;
}

export interface ArchitectureObservabilityBackendPayload {
  kind: string;
  needs_collector?: boolean;
  needs_sidecar?: boolean;
  references?: Array<Record<string, unknown>>;
}

export interface ArchitectureAuthProviderPayload {
  provider: string;
  is_cloud_native?: boolean;
  references?: Array<Record<string, unknown>>;
}

export interface ArchitectureFeatureFlagBackendPayload {
  provider: string;
  needs_relay?: boolean;
  references?: Array<Record<string, unknown>>;
}

export interface ArchitectureWorkflowPayload {
  kind: string;
  name: string;
  file: string;
  states?: number;
}

export interface ArchitectureDataIntegrationPayload {
  kind: string;
  requires_provisioning?: boolean;
  references?: Array<Record<string, unknown>>;
}

export interface ArchitectureComplianceSignalsPayload {
  pii_detected?: boolean;
  pii_fields?: string[];
  hipaa_indicated?: boolean;
  region_pins?: string[];
}

export interface ArchitectureServicePayload {
  name: string;
  path?: string;
  language?: string;
  framework?: string;
  exposed_ports?: number[];
  health_port?: number;
  health_endpoint?: string;
  start_command?: string;
  build_command?: string;
  build_output_dir?: string;
  kind?: string;          // ServiceKind enum string
  dependencies?: Record<string, string>;
  [key: string]: unknown;
}

export interface ArchitectureEdgePayload {
  service_from: string;
  service_to: string;
  protocol?: string;
  frequency_per_sec?: number;
  is_critical?: boolean;
  communication_pattern?: string;
  [key: string]: unknown;
}

export interface ArchitectureExternalServicePayload {
  type: string;
  name: string;
  version?: string;
  subtype?: string;
  source?: string;
  [key: string]: unknown;
}

/** Mirrors `InferredExternalSaaS` in pipeline_state.py — an advisory,
 *  LLM-inferred third-party SaaS the operator can confirm in the wizard. */
export interface ArchitectureInferredSaaSPayload {
  raw_value: string;          // anchor — sent back as a confirmed id
  from_service?: string | null;
  provider?: string;          // stripe, openai, sendgrid, …
  category?: string;          // payment|ai|email|…
  managed?: boolean;
  confidence?: string;        // low|medium|high
  source?: string;
}

/**
 * Server-side shape of `audit_report` exposed by /pipeline/status.
 * Schema mirrors `AuditReport` in pipeline_state.py.  `findings` arrays
 * are passed as untyped dicts because the backend AuditReport stores
 * them as `list[dict]` — each step that consumes them adapts to its
 * preferred shape (SecurityFindings UI, IaCFinding cards, etc.).
 */
export interface AuditReportPayload {
  /** Per-scanner soft failures from this run.  When non-empty, the UI
   *  should render a banner like "Trivy didn't complete cleanly — N
   *  findings shown may be incomplete" so a 0-findings result with a
   *  scanner crash doesn't read as "clean repo." */
  scanner_warnings?: string[];
  fixable_findings:   SecurityScanFinding[];
  unfixable_findings: SecurityScanFinding[];
  critical_count:     number;
  high_count:         number;
  compliance_passed:  boolean;
}

export interface TerraformResponse {
  run_id: string;
  terraform: string;
}

/** A GitHub token stored in the user/org vault (metadata only). */
export interface GithubTokenInfo {
  name: string;                 // vault secret name — used as github_token_ref
  created_on?: string | null;
  updated_on?: string | null;
}

export interface GithubTokensResponse {
  tokens: GithubTokenInfo[];
  has_default: boolean;         // a process-wide default GITHUB_TOKEN exists
}

/** Push a run's generated IaC artifacts to GitHub (deploy-approval gate). */
export interface CommitArtifactsPayload {
  branch?: string;
  commit_message?: string;
  open_pr?: boolean;
  base_dir?: string;
}

export interface CommitArtifactsResponse {
  branch: string;
  commit_sha: string | null;
  commit_url: string | null;
  pr_url: string | null;
  committed: string[];
  skipped: { file: string; reason: string }[];
}

/** One step in the observability/deploy timeline. */
export interface DeploymentEventPayload {
  ts: string;
  kind: string;
  detail?: string;
}

/** Outcome of the observability/deploy stage (Step 8 / ObservabilityPage).
 *  v1 is infra-only: `health_passed`/LIVE mean "infrastructure provisioned",
 *  not "app reachable", and `endpoints` is empty. */
export interface DeploymentReportPayload {
  status: string;                         // pending|deploying|live|rolled_back|failed
  cloud: string;
  applied: boolean;
  dry_run: boolean;
  resources_created: number;
  outputs: Record<string, unknown>;
  endpoints: string[];
  health_passed: boolean;
  remediations: string[];
  events: DeploymentEventPayload[];
  error?: string | null;
  state_backend_ref: string;
  duration_seconds: number;
  // App reachability (phases B–D):
  app_deployed?: boolean;
  app_reachable?: boolean;
  app_url?: string;
  images_pushed?: string[];
  app_deploy_error?: string | null;
  health_snapshot?: ClusterHealth | null;
}

/** Live cluster health snapshot (pods/nodes/alerts) — observability/monitor.py. */
export interface ClusterHealth {
  ok: boolean;
  captured_at?: string;
  namespace?: string;
  error?: string | null;
  pods?: { name: string; phase: string; ready: boolean; restarts: number; cpu?: string; memory?: string; age?: string }[];
  nodes?: { name: string; ready: boolean }[];
  warnings?: string[];
  alerts?: { severity: string; resource?: string; message: string }[];
  summary?: {
    pods_total?: number; pods_ready?: number;
    nodes_ready?: number; nodes_total?: number;
    alerts?: number; healthy?: boolean;
  };
}

/** Generated container/orchestration artifacts grouped by kind.
 *  `dockerfiles` is keyed by service name; the others by filename. */
export interface IacArtifactsResponse {
  run_id: string;
  dockerfiles: Record<string, string>;
  k8s_manifests: Record<string, string>;
  helm_chart: Record<string, string>;
}

/** Per-service edits — undefined fields are left unchanged on the backend. */
export interface ServiceEditPayload {
  name: string;
  exposed_ports?: number[];
  start_command?: string;
  build_command?: string;
  kind?: string;
}

/** Operator-supplied external service (the full list replaces the report's). */
export interface ExternalServiceEditPayload {
  type: string;
  name: string;
  subtype?: string;
}

/** Operator edits to a single ingress route's TLS / auth posture. */
export interface IngressRouteEditPayload {
  path: string;
  service_name: string;
  tls_enabled?: boolean;
  auth_required?: boolean;
}

/** Connection string for an EXTERNAL data dependency (kept external, not
 *  provisioned). Wired into the app's K8s Secret at deploy; never persisted. */
export interface ExternalSecretPayload {
  service_name?: string;
  env_var: string;
  value: string;
}

/** Operator edits to a single service's workload sizing. */
export interface WorkloadProfileEditPayload {
  service_name: string;
  recommended_replicas?: number;
  recommended_cpu?: string;
  recommended_memory?: string;
}

/** Operator edits to the report's key generation fields, applied on approval. */
export interface ReportEditsPayload {
  services?: ServiceEditPayload[];
  secret_env_vars?: string[];
  config_env_vars?: string[];
  external_services?: ExternalServiceEditPayload[];
  ingress_routes?: IngressRouteEditPayload[];
  workload_profiles?: WorkloadProfileEditPayload[];
  /** Managed-vs-external choice per data dependency name. */
  data_service_modes?: Record<string, string>;
  /** Connection strings for external (non-provisioned) data dependencies. */
  external_secrets?: ExternalSecretPayload[];
  min_cpu?: string;
  min_memory?: string;
  min_replicas?: number;
  enable_hpa?: boolean;
  hpa_min_replicas?: number;
  hpa_max_replicas?: number;
  hpa_target_cpu_percent?: number;
  hpa_target_memory_percent?: number;
}

export interface ApprovalPayload {
  approved: boolean;
  comment: string;
  /** raw_value anchors of inferred_saas entries the operator confirmed;
   *  promoted to external_services on the backend when approving. */
  confirmed_saas?: string[];
  /** Operator edits to key generation fields, applied on approval. */
  report_edits?: ReportEditsPayload;
}

// ── Security scan ────────────────────────────────────────────────────────────

export interface ProposedFix {
  before: string;
  after: string;
  reasoning: string;
}

export interface SecurityScanFinding {
  tool: string;
  type: string;
  rule_id: string;
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'UNKNOWN';
  title: string;
  message: string;
  file: string;
  line: number;
  resource: string;
  version: string;
  fixed_version: string;
  code: string;
  guideline?: string;
  fixable: boolean;
  fix_type: string;
  fix_difficulty: string;
  requires_human_intervention: boolean;
  fix_guidance: string;
  proposed_fix?: ProposedFix;
}

export interface SecurityScanSummary {
  compliance_passed: boolean;
  total: number;
  critical: number;
  high: number;
  medium: number;
  low: number;
}

export interface SecurityScanRunResponse {
  scan_id: string;
  status: string;
  message: string;
}

export interface SecurityScanStatusResponse {
  scan_id: string;
  status: 'pending' | 'running' | 'completed' | 'failed';
  repo_url: string;
  summary: SecurityScanSummary | null;
  findings: SecurityScanFinding[];
  error: string | null;
}

// One approved fix to commit — `before` is replaced with `after` in `file`.
export interface FixToCommit {
  file: string;
  before: string;
  after: string;
}

export interface CommitFixesResponse {
  branch: string;
  commit_sha: string | null;
  commit_url: string | null;
  pr_url: string | null;
  applied: string[];
  skipped: { file: string; reason: string }[];
}

class ApiClient {
  private instance: AxiosInstance;

  constructor() {
    this.instance = axios.create({
      baseURL: API_BASE_URL,
      headers: {
        'Content-Type': 'application/json',
      },
    });

    this.instance.interceptors.response.use(
      (response) => response,
      (error) => {
        if (error.response?.status === 401) {
          window.location.href = '/login';
        }
        return Promise.reject(error);
      }
    );
  }

  async startPipeline(
    repoUrl: string,
    opts: {
      // 'auto' (or omitted) → backend leaves preferred_cloud None so the
      // cloud_selector infers it; a concrete value pins the cloud.
      cloudProvider?: string;
      // IDs of the org's custom OPA policies the user selected to enforce
      // (obligatory + ticked optional/user). The iac_security agent evaluates
      // exactly these, scoped to the run's org_id + provider.
      customPolicies?: string[];
      orgId?: string | null;
      userId?: string | null;
      // Vault secret name of the GitHub token to clone/commit with. Omit to
      // use the process-wide default token.
      githubTokenRef?: string | null;
      // When true, the post-approval observability stage performs a REAL
      // `terraform apply` against the connected cloud account (default false →
      // a plan-only dry run that spends nothing).
      enableDeploy?: boolean;
    } = {},
  ): Promise<PipelineResponse> {
    const body: Record<string, unknown> = {
      repo_url: repoUrl,
      // Always send (incl. 'auto'); backend maps an unknown value → infer.
      cloud_provider: opts.cloudProvider || 'auto',
    };
    if (opts.customPolicies?.length) body.custom_policies = opts.customPolicies;
    if (opts.orgId) body.org_id = opts.orgId;
    if (opts.userId) body.user_id = opts.userId;
    if (opts.githubTokenRef) body.github_token_ref = opts.githubTokenRef;
    if (opts.enableDeploy) body.enable_deploy = true;
    const response = await this.instance.post<PipelineResponse>('/pipeline/run', body);
    return response.data;
  }

  /** List the GitHub tokens stored in the user/org vault (metadata only —
   *  values never leave the vault). The wizard prompts a pick when >1. */
  async listGithubTokens(
    opts: { userId?: string | null; orgId?: string | null } = {},
  ): Promise<GithubTokensResponse> {
    const response = await this.instance.get<GithubTokensResponse>('/pipeline/github-tokens', {
      params: { user_id: opts.userId, org_id: opts.orgId },
    });
    return response.data;
  }

  async getPipelineStatus(runId: string): Promise<PipelineStatusResponse> {
    const response = await this.instance.get<PipelineStatusResponse>(`/pipeline/status/${runId}`);
    return response.data;
  }

  /** List persisted pipeline runs (newest first) for the dashboard. */
  async listPipelineRuns(
    params: { orgId?: string; userId?: string; status?: string; limit?: number } = {},
  ): Promise<PipelineRunListResponse> {
    const response = await this.instance.get<PipelineRunListResponse>('/pipeline/runs', {
      params: {
        org_id: params.orgId,
        user_id: params.userId,
        status: params.status,
        limit: params.limit,
      },
    });
    return response.data;
  }

  /** List runs that performed a real deployment (have persisted Terraform
   *  state) — the Deployments view. Excludes plan-only dry runs. */
  async listDeployments(
    params: { orgId?: string | null; userId?: string | null; limit?: number } = {},
  ): Promise<PipelineRunListResponse> {
    const response = await this.instance.get<PipelineRunListResponse>('/pipeline/deployments', {
      params: { org_id: params.orgId, user_id: params.userId, limit: params.limit },
    });
    return response.data;
  }

  /** Tear down a deployed run's infrastructure (terraform destroy). Runs in the
   *  background — poll the run's deployment_status for progress. */
  async destroyDeployment(runId: string): Promise<DestroyDeploymentResponse> {
    const response = await this.instance.post<DestroyDeploymentResponse>(
      `/pipeline/deployments/${runId}/destroy`,
    );
    return response.data;
  }

  /** Live health snapshot of a deployed run's cluster (pods/nodes/alerts),
   *  fetched on demand via kubectl. ~10–20s as it authenticates each call. */
  async getDeploymentHealth(runId: string): Promise<ClusterHealth> {
    const response = await this.instance.get<ClusterHealth>(
      `/pipeline/deployments/${runId}/health`,
    );
    return response.data;
  }

  async getTerraform(runId: string): Promise<TerraformResponse> {
    const response = await this.instance.get<TerraformResponse>(`/pipeline/terraform/${runId}`);
    return response.data;
  }

  /** Fetch the run's generated Dockerfiles / K8s manifests / Helm chart,
   *  grouped by kind. Live capture with a blob-storage fallback for old runs. */
  async getIacArtifacts(runId: string): Promise<IacArtifactsResponse> {
    const response = await this.instance.get<IacArtifactsResponse>(`/pipeline/iac-artifacts/${runId}`);
    return response.data;
  }

  /** Commit the run's generated IaC artifacts to GitHub (optionally opening a
   *  PR). Offered at the deploy-approval gate. */
  async commitRunArtifacts(runId: string, payload: CommitArtifactsPayload): Promise<CommitArtifactsResponse> {
    const response = await this.instance.post<CommitArtifactsResponse>(
      `/pipeline/commit-artifacts/${runId}`, payload,
    );
    return response.data;
  }

  /** Fetch a run's persisted artifacts from blob storage ({filename: content}).
   *  Works for old runs whose local workspace is gone. */
  async getRunArtifacts(runId: string): Promise<RunArtifactsResponse> {
    const response = await this.instance.get<RunArtifactsResponse>(`/pipeline/artifacts/${runId}`);
    return response.data;
  }

  async approvePipeline(runId: string, payload: ApprovalPayload): Promise<Record<string, unknown>> {
    const response = await this.instance.post(`/pipeline/approval/${runId}`, payload);
    return response.data;
  }

  /**
   * Decide a run paused at the SECURITY gate (source-security compliance
   * failed). `approved: true` overrides and continues; `approved: false`
   * follows the recommendation and blocks the run.
   */
  async approveSecurity(
    runId: string,
    payload: ApprovalPayload,
  ): Promise<Record<string, unknown>> {
    const response = await this.instance.post(
      `/pipeline/security-approval/${runId}`,
      payload,
    );
    return response.data;
  }

  /**
   * Approve or reject the EXTRACTED analysis at the first gate (verify the
   * code_intelligence facts before cloud selection + proposal). On approval
   * the backend applies report_edits + confirmed_saas, then resumes into
   * cloud_selector → architecture_proposer (which pauses at the architecture
   * gate). On rejection the run is cancelled.
   */
  async approveExtraction(
    runId: string,
    payload: ApprovalPayload,
  ): Promise<Record<string, unknown>> {
    const response = await this.instance.post(
      `/pipeline/extraction-approval/${runId}`,
      payload,
    );
    return response.data;
  }

  /**
   * Approve or reject the proposed deployment architecture at the second
   * gate. On approval the backend resumes (artifact_generator → iac_generator
   * → … → finops); on rejection the run is cancelled.
   */
  async approveArchitecture(
    runId: string,
    payload: ApprovalPayload,
  ): Promise<Record<string, unknown>> {
    const response = await this.instance.post(
      `/pipeline/architecture-approval/${runId}`,
      payload,
    );
    return response.data;
  }

  async getHealth(): Promise<{ status: string; service: string }> {
    const response = await this.instance.get('/health');
    return response.data;
  }

  async startSecurityScan(repoUrl: string): Promise<SecurityScanRunResponse> {
    const response = await this.instance.post<SecurityScanRunResponse>('/security-scan/run', {
      repo_url: repoUrl,
    });
    return response.data;
  }

  async getSecurityScanStatus(scanId: string): Promise<SecurityScanStatusResponse> {
    const response = await this.instance.get<SecurityScanStatusResponse>(
      `/security-scan/status/${scanId}`,
    );
    return response.data;
  }

  /** Commit the approved LLM-proposed fixes to a branch on GitHub. */
  async commitSecurityFixes(
    repoUrl: string,
    fixes: FixToCommit[],
    options: { branch?: string; openPr?: boolean } = {},
  ): Promise<CommitFixesResponse> {
    const response = await this.instance.post<CommitFixesResponse>('/security-scan/commit', {
      repo_url: repoUrl,
      fixes,
      branch: options.branch ?? 'nephelix/security-fixes',
      open_pr: options.openPr ?? true,
    });
    return response.data;
  }
}

export const apiClient = new ApiClient();
