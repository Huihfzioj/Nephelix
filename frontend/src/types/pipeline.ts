import { PipelineStage, PipelineStatus, StageResult } from './index'

export type { PipelineStage, PipelineStatus, StageResult }

export interface PipelineRunQuery {
  skip?: number
  limit?: number
  status?: PipelineStatus
}

export interface PipelineStatusResponse {
  run: {
    id: string
    repositoryUrl: string
    status: PipelineStatus
    currentStage: PipelineStage
    createdAt: string
    updatedAt: string
    completedAt?: string
    errorMessage?: string
  }
  stages: StageResult[]
  progress: number
}

export interface CreatePipelineRequest {
  repositoryUrl: string
  branch?: string
  cloudProvider?: string
}
