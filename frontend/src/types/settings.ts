export type OrgRole = 'admin' | 'member';
export type CloudType = 'aws' | 'azure' | 'gcp';
export type AccountStatus = 'pending' | 'active' | 'invalid';
export type CredentialType =
  | 'github_token'
  | 'azure_service_principal'
  | 'aws_access_key'
  | 'gcp_service_account'
  | 'docker_registry'
  | 'ssh_private_key'
  | 'generic';

export interface Organization {
  id: string;
  name: string;
  slug: string;
  vault_name: string | null;
  created_at: string;
}

export interface OrgMember {
  user_id: string;
  email: string;
  role: OrgRole;
  joined_at: string;
}

export interface Credential {
  name: string;
  credential_type: CredentialType;
  created_on: string | null;
  updated_on: string | null;
  enabled: boolean;
}

export interface CloudAccount {
  id: string;
  org_id: string | null;
  user_id: string | null;
  alias: string;
  cloud_type: CloudType;
  account_id: string | null;
  status: AccountStatus;
  error_message: string | null;
  last_validated_at: string | null;
  last_synced_at: string | null;
  monthly_budget_usd: number | null;
  daily_budget_usd: number | null;
  alert_threshold_pct: number | null;
  last_report_cost_usd: number | null;
  last_report_period: string | null;
  created_at: string;
}
