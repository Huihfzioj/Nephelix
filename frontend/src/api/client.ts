import axios, { AxiosInstance } from 'axios';

const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

export interface PipelineResponse {
  run_id: string;
  status: string;
  message: string;
}

export interface PipelineStatusResponse {
  run_id: string;
  status: string;
  stage: string;
  architecture?: Record<string, unknown>;
  security_summary?: Record<string, unknown>;
  error?: string;
}

export interface TerraformResponse {
  run_id: string;
  terraform: string;
}

export interface ApprovalPayload {
  approved: boolean;
  comment: string;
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

  async startPipeline(repoUrl: string, cloudProvider = 'aws'): Promise<PipelineResponse> {
    const response = await this.instance.post<PipelineResponse>('/pipeline/run', {
      repo_url: repoUrl,
      cloud_provider: cloudProvider,
    });
    return response.data;
  }

  async getPipelineStatus(runId: string): Promise<PipelineStatusResponse> {
    const response = await this.instance.get<PipelineStatusResponse>(`/pipeline/status/${runId}`);
    return response.data;
  }

  async getTerraform(runId: string): Promise<TerraformResponse> {
    const response = await this.instance.get<TerraformResponse>(`/pipeline/terraform/${runId}`);
    return response.data;
  }

  async approvePipeline(runId: string, payload: ApprovalPayload): Promise<Record<string, unknown>> {
    const response = await this.instance.post(`/pipeline/approval/${runId}`, payload);
    return response.data;
  }

  async getHealth(): Promise<{ status: string; service: string }> {
    const response = await this.instance.get('/health');
    return response.data;
  }

  async startSecurityScan(
    repoUrl: string,
    policyProfile = 'standard',
  ): Promise<SecurityScanRunResponse> {
    const response = await this.instance.post<SecurityScanRunResponse>('/security-scan/run', {
      repo_url: repoUrl,
      policy_profile: policyProfile,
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
