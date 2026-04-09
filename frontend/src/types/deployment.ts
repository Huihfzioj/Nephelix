import { Deployment, InfrastructureInfo } from './index'

export type { Deployment, InfrastructureInfo }

export interface CreateDeploymentRequest {
  pipelineRunId: string
  name: string
  environment: 'dev' | 'staging' | 'production'
  cloudProvider: string
  region: string
  tags?: Record<string, string>
}

export interface DeploymentStatus {
  id: string
  pipelineRunId: string
  status: 'draft' | 'pending_approval' | 'approved' | 'deployed' | 'failed'
  approvalGate?: ApprovalGate
  deployment?: {
    id: string
    status: string
    progress: number
    logs?: string
  }
}

export interface ApprovalGate {
  id: string
  deploymentId: string
  status: 'pending' | 'approved' | 'rejected'
  reviewedBy?: string
  reviewedAt?: string
  comments?: string
  checklist?: ApprovalChecklistItem[]
}

export interface ApprovalChecklistItem {
  id: string
  title: string
  description?: string
  completed: boolean
  required: boolean
}

export interface ApprovalRequest {
  deploymentId: string
  action: 'approve' | 'reject'
  comments?: string
}

export interface DeploymentLog {
  timestamp: string
  level: 'info' | 'warn' | 'error' | 'debug'
  message: string
  details?: Record<string, unknown>
}

export interface DeploymentHistory {
  id: string
  deploymentId: string
  version: number
  status: string
  createdAt: string
  createdBy: string
  changes: DeploymentChange[]
}

export interface DeploymentChange {
  path: string
  type: 'added' | 'modified' | 'deleted'
  oldValue?: unknown
  newValue?: unknown
}
