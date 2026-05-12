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

/* ── Pipeline UI mock data (used by the 8-step pipeline pages) ── */

export const mockPipelineConfig = {
  repositoryUrl: 'https://github.com/company/microservices-platform',
  cloudPreference: 'aws' as const,
  organization: {
    id: 'org_001',
    name: 'Nephele Corp',
    logoUrl: '/logos/nephele-corp.svg',
    obligatoryPolicies: [
      { id: 'policy_gdpr_001', name: 'GDPR Data Residency', description: 'All data must reside in EU regions', canDisable: false, enabledBy: 'Organization', appliesTo: ['STRICT', 'STANDARD', 'MINIMAL'] as const },
      { id: 'policy_soc2_001', name: 'SOC2 Type II Compliance', description: 'Audit logging and encryption mandatory', canDisable: false, enabledBy: 'Organization', appliesTo: ['STRICT', 'STANDARD'] as const },
    ],
    optionalPolicies: [
      { id: 'policy_enhanced_logging', name: 'Enhanced Logging', description: 'Send all logs to centralized Datadog', canDisable: true, enabledBy: 'Organization', appliesTo: ['STRICT', 'STANDARD'] as const, enabled: true },
      { id: 'policy_multiregion', name: 'Multi-Region Setup', description: 'Deploy to multiple AWS regions for DR', canDisable: true, enabledBy: 'Organization', appliesTo: ['STRICT'] as const, enabled: false },
    ],
  },
  userSpecificPolicies: [
    { id: 'custom_001', name: 'No Public RDS', description: 'Block publicly accessible databases', enabled: true, enabledByDefault: true, createdBy: 'user@company.com' },
    { id: 'custom_002', name: 'Lambda Reserved Concurrency', description: 'All Lambda functions must have reserved concurrency', enabled: true, enabledByDefault: false, createdBy: 'user@company.com' },
  ],
  selectedProfile: 'STANDARD' as const,
};

export const mockVulnerabilityFindings = {
  fixable: [
    { id: 'vuln_cve_001', severity: 'CRITICAL' as const, type: 'CVE', tool: 'trivy', title: 'log4j RCE - CVE-2021-44228', package: 'log4j', currentVersion: '2.14.1', recommendedVersion: '2.17.1', riskAssessment: 'low', breaking: false, autoFix: { type: 'dependency-upgrade', file: 'pom.xml', before: '<version>2.14.1</version>', after: '<version>2.17.1</version>', reasoning: 'Patch version, no breaking changes' }, userAction: 'pending' as const },
    { id: 'vuln_secret_001', severity: 'CRITICAL' as const, type: 'Secret', tool: 'semgrep', title: 'Hardcoded AWS API Key', location: 'src/config.py:45', issue: 'AWS access key exposed in code', riskAssessment: 'low', autoFix: { type: 'secret-migration', file: 'src/config.py', before: 'AWS_KEY = "AKIAIOSFODNN7EXAMPLE"', after: 'AWS_KEY = os.environ.get("AWS_ACCESS_KEY_ID")', reasoning: 'Use environment variables instead of hardcoding' }, userAction: 'pending' as const },
    { id: 'vuln_crypto_001', severity: 'HIGH' as const, type: 'Weak Cryptography', tool: 'semgrep', title: 'MD5 Hash Usage', location: 'src/auth/password.py:12', issue: 'MD5 is cryptographically broken', riskAssessment: 'medium', autoFix: { type: 'code-refactor', file: 'src/auth/password.py', before: 'hashlib.md5(password.encode())', after: 'hashlib.sha256(password.encode())', reasoning: 'Use SHA-256 instead of MD5' }, userAction: 'pending' as const },
  ],
  unfixable: [
    { id: 'vuln_runtime_001', severity: 'HIGH' as const, type: 'EOL Runtime', tool: 'trivy', title: 'Python 2.7 End of Life', description: 'Application requires Python 2.7 which is no longer maintained. Contains 200+ known vulnerabilities.', rootCause: 'Legacy codebase uses Python 2-only libraries and syntax', solutions: [{ type: 'tutorial' as const, title: 'Migrate to Python 3', link: '/tutorials/python2-to-python3', effort: 'high', timeline: '2-4 weeks' }, { type: 'workaround' as const, title: 'Use Compatibility Layer', description: 'Use six library and 2to3 tool as temporary solution' }], userAction: 'pending' as const, acknowledged: false },
    { id: 'vuln_arch_001', severity: 'MEDIUM' as const, type: 'Architecture Issue', tool: 'semgrep', title: 'Application Runs as Root', description: 'Docker container runs with UID 0 (root), violating principle of least privilege.', rootCause: 'No USER directive in Dockerfile', solutions: [{ type: 'guide' as const, title: 'Create Non-Root User', description: 'Add USER appuser to Dockerfile', code: 'RUN useradd -m -u 1000 appuser\nUSER appuser' }], userAction: 'pending' as const, acknowledged: false },
  ],
};

export const mockAnalysis = {
  repositoryName: 'microservices-platform',
  repositoryUrl: 'https://github.com/company/microservices-platform',
  primaryLanguage: 'Python',
  architectureType: 'Microservices',
  frameworksDetected: [{ name: 'FastAPI', version: '0.104.1' }, { name: 'React', version: '18.2.0' }, { name: 'Express', version: '4.18.2' }],
  scanCompletion: 87,
  services: [
    { id: 'frontend', name: 'Frontend App', language: 'TypeScript', framework: 'React', type: 'service' as const, exposedPorts: [3000], criticality: 'high' as const, cpu: '0.5 vCPU', memory: '512 MB', status: 'running' as const },
    { id: 'api-gateway', name: 'API Gateway', language: 'Python', framework: 'FastAPI', type: 'service' as const, exposedPorts: [8080], criticality: 'high' as const, cpu: '1 vCPU', memory: '1 GB', status: 'running' as const },
    { id: 'auth-service', name: 'Auth Service', language: 'Python', framework: 'Flask', type: 'service' as const, exposedPorts: [8081], criticality: 'high' as const, cpu: '0.5 vCPU', memory: '512 MB', status: 'running' as const },
    { id: 'user-service', name: 'User Service', language: 'JavaScript', framework: 'Express', type: 'service' as const, exposedPorts: [8082], criticality: 'medium' as const, cpu: '0.5 vCPU', memory: '512 MB', status: 'running' as const },
    { id: 'payment-service', name: 'Payment Service', language: 'Go', framework: 'Gin', type: 'service' as const, exposedPorts: [8084], criticality: 'high' as const, cpu: '1 vCPU', memory: '1 GB', status: 'running' as const },
    { id: 'notification', name: 'Notification Service', language: 'Go', framework: 'Gin', type: 'service' as const, exposedPorts: [8083], criticality: 'low' as const, cpu: '0.25 vCPU', memory: '256 MB', status: 'running' as const },
    { id: 'postgres', name: 'PostgreSQL', language: '', framework: '', type: 'external' as const, serviceType: 'database' as const, criticality: 'high' as const, version: '15.4' },
    { id: 'redis', name: 'Redis Cache', language: '', framework: '', type: 'external' as const, serviceType: 'cache' as const, criticality: 'medium' as const, version: '7.2' },
    { id: 'kafka', name: 'Kafka', language: '', framework: '', type: 'external' as const, serviceType: 'queue' as const, criticality: 'medium' as const, version: '3.6' },
  ],
  edges: [
    { id: 'e1', source: 'frontend', target: 'api-gateway', protocol: 'http' as const, frequencyPerSec: 120, dataSizeKb: 3.2, isCritical: true },
    { id: 'e2', source: 'api-gateway', target: 'auth-service', protocol: 'grpc' as const, frequencyPerSec: 80, dataSizeKb: 1.1, isCritical: true },
    { id: 'e3', source: 'api-gateway', target: 'user-service', protocol: 'http' as const, frequencyPerSec: 60, dataSizeKb: 2.5, isCritical: false },
    { id: 'e4', source: 'auth-service', target: 'postgres', protocol: 'database' as const, frequencyPerSec: 50, dataSizeKb: 4.2, isCritical: true },
    { id: 'e5', source: 'user-service', target: 'postgres', protocol: 'database' as const, frequencyPerSec: 40, dataSizeKb: 3.8, isCritical: true },
    { id: 'e6', source: 'auth-service', target: 'redis', protocol: 'redis' as const, frequencyPerSec: 200, dataSizeKb: 0.3, isCritical: false },
    { id: 'e7', source: 'api-gateway', target: 'payment-service', protocol: 'grpc' as const, frequencyPerSec: 15, dataSizeKb: 1.8, isCritical: true },
    { id: 'e8', source: 'payment-service', target: 'postgres', protocol: 'database' as const, frequencyPerSec: 25, dataSizeKb: 2.0, isCritical: true },
  ],
  dependencies: [
    { name: 'fastapi', version: '0.104.1', type: 'runtime' as const, language: 'Python' },
    { name: 'react', version: '18.2.0', type: 'runtime' as const, language: 'TypeScript' },
    { name: 'express', version: '4.18.2', type: 'runtime' as const, language: 'JavaScript' },
    { name: 'postgresql', version: '15.4', type: 'external' as const, language: '' },
    { name: 'redis', version: '7.2', type: 'external' as const, language: '' },
  ],
};

export const mockTerraformGeneration = {
  generationStatus: 'completed' as const,
  validationLayers: [
    { layer: 'syntax' as const, status: 'passed' as const, duration: 1, checks: 250, issues: 0 },
    { layer: 'semantic' as const, status: 'passed' as const, duration: 8, checks: 180, issues: 0 },
    { layer: 'cost' as const, status: 'passed' as const, duration: 3, estimate: { monthly: 1240, annual: 14880, currency: 'USD' } },
  ],
  generatedFiles: {
    'main.tf': `# Nephele Platform Infrastructure
terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = { source = "hashicorp/aws"; version = "~> 5.0" }
  }
}

provider "aws" { region = var.aws_region }

resource "aws_vpc" "main" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_hostnames = true
  tags = { Name = "\${var.project_name}-vpc" }
}

resource "aws_ecs_cluster" "main" {
  name = "\${var.project_name}-cluster"
  setting { name = "containerInsights"; value = "enabled" }
}

resource "aws_db_instance" "postgres" {
  identifier        = "\${var.project_name}-db"
  engine            = "postgres"
  engine_version    = "15.4"
  instance_class    = "db.t3.medium"
  allocated_storage = var.storage_size
  multi_az          = var.high_availability
}

resource "aws_elasticache_cluster" "redis" {
  cluster_id      = "\${var.project_name}-redis"
  engine          = "redis"
  engine_version  = "7.2"
  node_type       = "cache.t3.micro"
  num_cache_nodes = 1
}`,
    'variables.tf': `variable "aws_region" { default = "us-east-1" }
variable "project_name" { default = "nephele" }
variable "environment" { default = "dev" }
variable "storage_size" { default = 20 }
variable "high_availability" { default = false }
variable "db_username" { sensitive = true }
variable "db_password" { sensitive = true }`,
    'outputs.tf': `output "vpc_id" { value = aws_vpc.main.id }
output "ecs_cluster_arn" { value = aws_ecs_cluster.main.arn }
output "db_endpoint" { value = aws_db_instance.postgres.endpoint }`,
  },
  totalLines: 450,
};

export const mockIaCAudit = {
  checkov: {
    totalChecks: 120, passed: 112, failed: 8,
    findings: [
      { id: 'finding_sec_001', checkId: 'CKV_AWS_21', severity: 'CRITICAL' as const, title: 'Security group allows 0.0.0.0/0 on port 3306', resource: 'aws_security_group.db_access', tool: 'checkov', fixable: true, currentValue: 'cidr_blocks = ["0.0.0.0/0"]', suggestedValue: 'cidr_blocks = ["10.0.0.0/8"]', riskLevel: 'low', userAction: 'pending' as const },
      { id: 'finding_sec_002', checkId: 'CKV_AWS_18', severity: 'CRITICAL' as const, title: 'S3 bucket logging not enabled', resource: 'aws_s3_bucket.data', tool: 'checkov', fixable: true, currentValue: 'logging { }', suggestedValue: 'logging { target_bucket = aws_s3_bucket.logs.id }', riskLevel: 'low', userAction: 'pending' as const },
      { id: 'finding_sec_003', checkId: 'CKV_AWS_145', severity: 'HIGH' as const, title: 'RDS encryption not enabled', resource: 'aws_db_instance.postgres', tool: 'checkov', fixable: true, currentValue: 'storage_encrypted = false', suggestedValue: 'storage_encrypted = true', riskLevel: 'low', userAction: 'pending' as const },
    ],
  },
  trivy: {
    imagesScanned: 5, vulnerabilities: 5,
    findings: [
      { id: 'finding_trivy_001', severity: 'CRITICAL' as const, title: 'Ubuntu 16.04 base image - kernel vulnerabilities', tool: 'trivy', fixable: false, image: 'ubuntu:16.04', vulnCount: 3200, solution: 'Upgrade to ubuntu:22.04 LTS', userAction: 'pending' as const },
      { id: 'finding_trivy_002', severity: 'HIGH' as const, title: 'OpenSSL vulnerability in node:14', tool: 'trivy', fixable: true, image: 'node:14', vulnCount: 45, solution: 'Upgrade to node:20-alpine', userAction: 'pending' as const },
    ],
  },
  opaBuiltIn: { profilesEvaluated: ['STANDARD'], policiesRun: 45, violations: 2 },
  opaCustom: { policiesRun: 8, violations: 1, violatingPolicy: { name: 'Lambda Reserved Concurrency', violation: 'Lambda function notification-processor missing reserved concurrency' } },
};

export const mockApprovalGate = {
  runId: 'run_001',
  status: 'pending_approval' as const,
  initiatedBy: 'user@company.com',
  summaryData: { securityFindings: 18, fixableIssues: 14, fixesApproved: 12, complianceStatus: 'PASS', costMonthly: 1240, costAnnual: 14880 },
  githubPRDetails: { branch: 'nephele/infrastructure-20260414-001', prTitle: 'Infrastructure: Deploy microservices to AWS', filesChanged: 3, linesAdded: 500 },
};

export const mockDeployment = {
  runId: 'run_001', status: 'completed' as const,
  startedAt: '2026-04-14T10:30:00Z', completedAt: '2026-04-14T10:47:00Z',
  steps: [
    { name: 'GitHub PR Merge', status: 'completed' as const, duration: 60, timestamp: '2026-04-14T10:30:00Z' },
    { name: 'Terraform Init', status: 'completed' as const, duration: 120, timestamp: '2026-04-14T10:31:00Z' },
    { name: 'Terraform Plan', status: 'completed' as const, duration: 30, timestamp: '2026-04-14T10:34:00Z', resourceChanges: { create: 45, modify: 0, destroy: 0 } },
    { name: 'Terraform Apply', status: 'completed' as const, duration: 600, timestamp: '2026-04-14T10:39:00Z' },
    { name: 'Health Checks', status: 'completed' as const, duration: 45, timestamp: '2026-04-14T10:44:00Z', servicesHealthy: 8, failedServices: 0 },
    { name: 'Configure Monitoring', status: 'completed' as const, duration: 180, timestamp: '2026-04-14T10:46:00Z' },
  ],
  deployedInfrastructure: { cloudProvider: 'AWS', region: 'us-east-1', services: 8, databases: 2, caches: 1, queues: 1, loadBalancer: 'alb-main-123.us-east-1.elb.amazonaws.com' },
};

export const mockPipelineAgents = [
  { id: 'a1', name: 'Setup Sandbox', status: 'completed' as const, progress: 100, timeElapsed: '0m 45s', estimatedRemaining: '0s', currentTask: 'Completed' },
  { id: 'a2', name: 'Code Intelligence', status: 'running' as const, progress: 60, timeElapsed: '2m 30s', estimatedRemaining: '1m 30s', currentTask: 'Analyzing microservices architecture' },
  { id: 'a3', name: 'Source Security Scan', status: 'running' as const, progress: 40, timeElapsed: '1m 15s', estimatedRemaining: '2m 00s', currentTask: 'Scanning dependency vulnerabilities' },
  { id: 'a4', name: 'QA Testing', status: 'queued' as const, progress: 0, timeElapsed: '0s', estimatedRemaining: '~3m', currentTask: 'Waiting...' },
  { id: 'a5', name: 'Cloud Selector', status: 'queued' as const, progress: 0, timeElapsed: '0s', estimatedRemaining: '~1m', currentTask: 'Waiting...' },
  { id: 'a6', name: 'IaC Generator', status: 'queued' as const, progress: 0, timeElapsed: '0s', estimatedRemaining: '~2m', currentTask: 'Waiting...' },
  { id: 'a7', name: 'IaC Security Scan', status: 'queued' as const, progress: 0, timeElapsed: '0s', estimatedRemaining: '~1m', currentTask: 'Waiting...' },
];

export const mockPipelineLogs = [
  { timestamp: '2026-04-14 10:30:45', message: 'Starting Code Intelligence analysis...', level: 'info' as const },
  { timestamp: '2026-04-14 10:30:46', message: 'Detected 8 microservices', level: 'success' as const },
  { timestamp: '2026-04-14 10:30:47', message: 'Analyzing service dependencies...', level: 'info' as const },
  { timestamp: '2026-04-14 10:30:52', message: 'Found inter-service communication patterns', level: 'success' as const },
  { timestamp: '2026-04-14 10:31:00', message: 'Warning: Circular dependency detected between auth-service and user-service', level: 'warning' as const },
  { timestamp: '2026-04-14 10:31:05', message: 'Starting Source Security Scan...', level: 'info' as const },
  { timestamp: '2026-04-14 10:31:10', message: 'Found 3 critical vulnerabilities', level: 'error' as const },
  { timestamp: '2026-04-14 10:31:15', message: 'Scanning npm packages for known CVEs...', level: 'info' as const },
];
