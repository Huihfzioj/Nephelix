// Core types and interfaces

export enum PipelineStage {
  SETUP_SANDBOX = 'setup_sandbox',
  CODE_INTELLIGENCE = 'code_intelligence',
  QA_TESTING = 'qa_testing',
  SOURCE_SECURITY_SCAN = 'source_security_scan',
  CLEANUP_SANDBOX = 'cleanup_sandbox',
  CLOUD_SELECTOR = 'cloud_selector',
  IAC_GENERATOR = 'iac_generator',
  IAC_SECURITY_SCAN = 'iac_security_scan',
  HUMAN_APPROVAL = 'human_approval',
  OBSERVABILITY = 'observability',
  FINOPS = 'finops',
}

export enum PipelineStatus {
  PENDING = 'pending',
  RUNNING = 'running',
  COMPLETED = 'completed',
  FAILED = 'failed',
  CANCELLED = 'cancelled',
}

export enum SeverityLevel {
  CRITICAL = 'critical',
  HIGH = 'high',
  MEDIUM = 'medium',
  LOW = 'low',
  INFO = 'info',
}

export interface PipelineRun {
  run_id: string
  repo_url: string
  status: PipelineStatus | string
  stage: string
  architecture?: Record<string, unknown>
  security_summary?: Record<string, unknown>
  error?: string
}

export interface StageResult {
  stage: PipelineStage
  status: PipelineStatus
  startedAt: string
  completedAt?: string
  duration?: number
  errorMessage?: string
  output?: Record<string, unknown>
}

export interface ArchitectureAnalysis {
  languages: LanguageInfo[]
  frameworks: FrameworkInfo[]
  architectureType: string
  microservices?: ServiceInfo[]
  dependencies: DependencyInfo[]
  codeQualityScore: number
  complexityScore: number
  maintenabilityIndex: number
}

export interface LanguageInfo {
  name: string
  percentage: number
  files: number
}

export interface FrameworkInfo {
  name: string
  version?: string
  purpose: string
}

export interface ServiceInfo {
  name: string
  technology: string
  responsibilities: string[]
}

export interface DependencyInfo {
  name: string
  version: string
  type: 'direct' | 'indirect'
  vulnerabilities: number
}

export interface SecurityFinding {
  id: string
  title: string
  description: string
  severity: SeverityLevel
  category: string
  location?: FileLocation
  recommendation: string
  evidence?: string
  cwe?: string
  cvss?: number
}

export interface FileLocation {
  path: string
  line?: number
  column?: number
}

export interface AuditReport {
  id: string
  pipelineRunId: string
  findings: SecurityFinding[]
  findingsSummary: FindingsSummary
  completedAt: string
}

export interface FindingsSummary {
  critical: number
  high: number
  medium: number
  low: number
  info: number
  total: number
}

export interface IaCFile {
  path: string
  content: string
  language: 'hcl' | 'json' | 'yaml'
  size: number
}

export interface IaCGeneration {
  id: string
  pipelineRunId: string
  files: IaCFile[]
  provider: string
  createdAt: string
}

export interface CostEstimate {
  monthly: number
  yearly: number
  currency: string
  breakdown: CostBreakdown[]
  recommendations: CostRecommendation[]
}

export interface CostBreakdown {
  service: string
  cost: number
  percentage: number
  estimatedUsage: string
}

export interface CostRecommendation {
  id: string
  title: string
  description: string
  estimatedSavings: number
  priority: 'high' | 'medium' | 'low'
}

export interface Deployment {
  id: string
  name: string
  repositoryUrl: string
  pipelineRunId: string
  status: 'draft' | 'pending_approval' | 'approved' | 'deployed' | 'failed'
  createdAt: string
  updatedAt: string
  deployedAt?: string
  infrastructure?: InfrastructureInfo
}

export interface InfrastructureInfo {
  provider: string
  region: string
  resources: InfrastructureResource[]
  totalCost: number
}

export interface InfrastructureResource {
  type: string
  name: string
  count: number
  estimatedCost: number
}

export interface User {
  id: string
  email: string
  name: string
  role: 'admin' | 'user' | 'viewer'
  createdAt: string
}

export interface AuthState {
  isAuthenticated: boolean
  user?: User
  token?: string
  loading: boolean
  error?: string
}

export interface ApiResponse<T = unknown> {
  success: boolean
  data?: T
  error?: string
  message?: string
}

export interface ApiError {
  code: string
  message: string
  details?: Record<string, unknown>
}
