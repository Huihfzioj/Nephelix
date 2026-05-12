export interface Service {
  id: string;
  name: string;
  language: string;
  framework: string;
  type: 'service' | 'external';
  serviceType?: 'database' | 'cache' | 'queue' | 'storage';
  exposedPorts?: number[];
  criticality: 'high' | 'medium' | 'low';
  version?: string;
  cpu?: string;
  memory?: string;
  status?: 'running' | 'stopped' | 'degraded';
}

export interface ServiceEdge {
  id: string;
  source: string;
  target: string;
  protocol: 'http' | 'grpc' | 'kafka' | 'database' | 'redis';
  frequencyPerSec: number;
  dataSizeKb: number;
  isCritical: boolean;
}

export interface Dependency {
  name: string;
  version: string;
  type: 'runtime' | 'package' | 'external';
  language: string;
}

export interface AnalysisReport {
  repositoryName: string;
  repositoryUrl: string;
  primaryLanguage: string;
  architectureType: string;
  frameworksDetected: { name: string; version: string }[];
  scanCompletion: number;
  services: Service[];
  edges: ServiceEdge[];
  dependencies: Dependency[];
}
