import { SeverityLevel, SecurityFinding, FileLocation } from './index'

export type { SeverityLevel, SecurityFinding, FileLocation }

export interface AuditReportResponse {
  id: string
  pipelineRunId: string
  findings: SecurityFinding[]
  findingsSummary: {
    critical: number
    high: number
    medium: number
    low: number
    info: number
    total: number
  }
  completedAt: string
}

export interface FindingFilter {
  severity?: SeverityLevel[]
  category?: string[]
  searchText?: string
}

export interface FindingStats {
  bySeverity: Record<SeverityLevel, number>
  byCategory: Record<string, number>
  trend?: FindingTrend[]
}

export interface FindingTrend {
  date: string
  count: number
  severity: SeverityLevel
}

export interface FindingDetail extends SecurityFinding {
  relatedFindings?: string[]
  remediationSteps?: string[]
  references?: string[]
}
