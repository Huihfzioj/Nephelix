/**
 * Mock pipeline runs shown on the dashboard when no real runs exist yet.
 * Shape matches the Helexia PipelineRun type (src/types/index.ts) extended
 * with the richer display fields used by the demo-style dashboard.
 */

export type DemoPipelineStatus =
  | 'completed'
  | 'running'
  | 'awaiting_approval'
  | 'failed'
  | 'pending';

export interface DemoPipelineRun {
  id: string;
  repositoryName: string;
  repositoryUrl: string;
  status: DemoPipelineStatus;
  currentStep: string;
  startedAt: string;
  completedAt?: string;
  progress: number;
  cloudProvider: string;
  costEstimate?: number; // USD / month
}

export const mockPipelineRuns: DemoPipelineRun[] = [
  {
    id: 'run_001',
    repositoryName: 'microservices-platform',
    repositoryUrl: 'https://github.com/company/microservices-platform',
    status: 'running',
    currentStep: 'IaC Security Scan',
    startedAt: '2026-04-14T10:30:00Z',
    progress: 62,
    cloudProvider: 'AWS',
    costEstimate: 1240,
  },
  {
    id: 'run_002',
    repositoryName: 'payment-service',
    repositoryUrl: 'https://github.com/company/payment-service',
    status: 'completed',
    currentStep: 'Post-Deploy',
    startedAt: '2026-04-12T08:00:00Z',
    completedAt: '2026-04-12T08:47:00Z',
    progress: 100,
    cloudProvider: 'AWS',
    costEstimate: 680,
  },
  {
    id: 'run_003',
    repositoryName: 'auth-gateway',
    repositoryUrl: 'https://github.com/company/auth-gateway',
    status: 'awaiting_approval',
    currentStep: 'Human Approval',
    startedAt: '2026-04-13T14:00:00Z',
    progress: 75,
    cloudProvider: 'GCP',
    costEstimate: 920,
  },
  {
    id: 'run_004',
    repositoryName: 'data-pipeline',
    repositoryUrl: 'https://github.com/company/data-pipeline',
    status: 'failed',
    currentStep: 'IaC Generator',
    startedAt: '2026-04-11T09:00:00Z',
    progress: 45,
    cloudProvider: 'Azure',
  },
];
