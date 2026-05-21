export type AgentStatus = 'completed' | 'running' | 'queued' | 'failed' | 'paused';

export type PipelineStepId =
  | 'repo-policy'
  | 'source-analysis'
  | 'architecture'
  | 'terraform'
  | 'iac-security'
  | 'approval'
  | 'deployment'
  | 'post-deploy';

export interface PipelineAgent {
  id: string;
  name: string;
  status: AgentStatus;
  progress: number;
  timeElapsed: string;
  estimatedRemaining: string;
  currentTask: string;
}

export interface LogEntry {
  timestamp: string;
  message: string;
  level: 'info' | 'warning' | 'error' | 'success';
}

// Step 1
export type SecurityProfile = 'STRICT' | 'STANDARD' | 'MINIMAL';

export interface OrganizationPolicy {
  id: string;
  name: string;
  description: string;
  canDisable: boolean;
  enabledBy: string;
  appliesTo?: SecurityProfile[];   // legacy — security profiles dropped from the pipeline
  enabled?: boolean;
}

export interface UserPolicy {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  enabledByDefault: boolean;
  createdBy: string;
}

export interface Organization {
  id: string;
  name: string;
  logoUrl: string;
  obligatoryPolicies: OrganizationPolicy[];
  optionalPolicies: OrganizationPolicy[];
}

export interface PipelineConfig {
  repositoryUrl: string;
  cloudPreference: 'aws' | 'gcp' | 'azure';
  organization: Organization;
  userSpecificPolicies: UserPolicy[];
  selectedProfile: SecurityProfile;
}

// Step 2
export interface AutoFix {
  type: string;
  file: string;
  before: string;
  after: string;
  reasoning: string;
}

export interface FixableVulnerability {
  id: string;
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
  type: string;
  tool: string;
  title: string;
  package?: string;
  currentVersion?: string;
  recommendedVersion?: string;
  location?: string;
  issue?: string;
  riskAssessment: string;
  breaking?: boolean;
  autoFix: AutoFix;
  userAction: 'pending' | 'approved' | 'declined';
}

export interface UnfixableSolution {
  type: 'tutorial' | 'workaround' | 'escalate' | 'guide';
  title: string;
  description?: string;
  link?: string;
  effort?: string;
  timeline?: string;
  code?: string;
}

export interface UnfixableVulnerability {
  id: string;
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
  type: string;
  tool: string;
  title: string;
  description: string;
  rootCause: string;
  solutions: UnfixableSolution[];
  userAction: 'pending' | 'acknowledged';
  acknowledged: boolean;
}

export interface VulnerabilityFindings {
  fixable: FixableVulnerability[];
  unfixable: UnfixableVulnerability[];
}

// Step 4
export interface ValidationLayer {
  layer: 'syntax' | 'semantic' | 'cost';
  status: 'passed' | 'failed' | 'running' | 'pending';
  duration: number;
  checks?: number;
  issues?: number;
  estimate?: { monthly: number; annual: number; currency: string };
  error?: string;
}

export interface TerraformGenerationResult {
  generationStatus: 'running' | 'completed' | 'failed';
  validationLayers: ValidationLayer[];
  generatedFiles: Record<string, string>;
  totalLines: number;
}

// Step 5
export interface IaCFinding {
  id: string;
  checkId?: string;
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
  title: string;
  resource?: string;
  tool: string;
  fixable: boolean;
  currentValue?: string;
  suggestedValue?: string;
  riskLevel?: string;
  image?: string;
  vulnCount?: number;
  solution?: string;
  userAction: 'pending' | 'approved' | 'declined' | 'acknowledged';
}

export interface IaCAuditResults {
  checkov: { totalChecks: number; passed: number; failed: number; findings: IaCFinding[] };
  trivy: { imagesScanned: number; vulnerabilities: number; findings: IaCFinding[] };
  opaBuiltIn: { profilesEvaluated: string[]; policiesRun: number; violations: number };
  opaCustom: { policiesRun: number; violations: number; violatingPolicy?: { name: string; violation: string } };
}

// Step 6
export interface ApprovalGate {
  runId: string;
  status: 'pending_approval' | 'approved' | 'rejected' | 'changes_requested';
  initiatedBy: string;
  summaryData: {
    securityFindings: number;
    fixableIssues: number;
    fixesApproved: number;
    complianceStatus: string;
    costMonthly: number;
    costAnnual: number;
  };
  githubPRDetails: {
    branch: string;
    prTitle: string;
    filesChanged: number;
    linesAdded: number;
  };
}

// Step 7
export interface DeploymentStep {
  name: string;
  status: 'completed' | 'running' | 'pending' | 'failed';
  duration: number;
  timestamp: string;
  resourceChanges?: { create: number; modify: number; destroy: number };
  servicesHealthy?: number;
  failedServices?: number;
}

export interface DeploymentResult {
  runId: string;
  status: 'running' | 'completed' | 'failed';
  startedAt: string;
  completedAt?: string;
  steps: DeploymentStep[];
  deployedInfrastructure?: {
    cloudProvider: string;
    region: string;
    services: number;
    databases: number;
    caches: number;
    queues: number;
    loadBalancer: string;
  };
}
