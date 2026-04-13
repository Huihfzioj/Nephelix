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
}

export const apiClient = new ApiClient();
