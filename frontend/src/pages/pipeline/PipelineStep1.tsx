import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  Building2,
  ChevronRight,
  Globe,
  Loader2,
  Lock,
  RefreshCw,
  User,
  Wand2,
} from 'lucide-react';
import type { OrganizationPolicy, UserPolicy } from '@/types/pipeline-ui';
import {
  getAuthIds,
  getCurrentUserEmail,
  listPolicies,
  type PolicyResponse,
} from '@/api/policyApi';
import { listMyOrgs } from '@/api/settingsApi';
import { apiClient } from '@/api/client';

function parseTags(raw: string | undefined): Record<string, string> {
  if (!raw) return {};
  return Object.fromEntries(
    raw.split(',').filter(Boolean).map((tag) => {
      const idx = tag.indexOf(':');
      return idx < 0
        ? [tag.trim(), '']
        : [tag.slice(0, idx).trim(), tag.slice(idx + 1).trim()];
    }),
  );
}

function isOrgPolicy(policy: PolicyResponse): boolean {
  return policy.scope === 'org' || policy.adoption_status === 'org_adopted';
}

function isMandatoryPolicy(policy: PolicyResponse): boolean {
  const tags = parseTags(policy.tags);
  return (
    tags.mandatory === 'true' ||
    tags.required === 'true' ||
    tags.canDisable === 'false' ||
    tags.disableable === 'false'
  );
}

function toOrganizationPolicy(policy: PolicyResponse, canDisable: boolean): OrganizationPolicy {
  return {
    id: policy.id,
    name: policy.name,
    description: policy.description,
    canDisable,
    enabledBy: 'Organization',
    enabled: policy.enabled,
  };
}

function toUserPolicy(policy: PolicyResponse): UserPolicy {
  const email = getCurrentUserEmail();
  return {
    id: policy.id,
    name: policy.name,
    description: policy.description,
    enabled: policy.enabled,
    enabledByDefault: policy.enabled,
    createdBy: email || policy.created_by || 'Current user',
  };
}

const PipelineStep1: React.FC = () => {
  const navigate = useNavigate();
  const { userId, orgId } = getAuthIds();

  const [repoUrl, setRepoUrl] = useState('');
  // 'auto' = let the pipeline infer the cloud from the code's detected SDK
  // usage (no preferred_cloud sent → backend leaves it None → cloud_selector
  // infers).  A concrete value pins the cloud explicitly.
  const [cloudPref, setCloudPref] = useState<'aws' | 'gcp' | 'azure' | 'auto'>('auto');
  const [orgName, setOrgName] = useState('Organization');
  const [obligatoryPolicies, setObligatoryPolicies] = useState<OrganizationPolicy[]>([]);
  const [optionalPolicies, setOptionalPolicies] = useState<OrganizationPolicy[]>([]);
  const [userPolicies, setUserPolicies] = useState<UserPolicy[]>([]);
  const [policiesLoading, setPoliciesLoading] = useState(true);
  const [policiesError, setPoliciesError] = useState<string | null>(null);
  // Pipeline-start state (separate from policy loading so a slow policies
  // request can't block the user from kicking off a run).
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  useEffect(() => {
    let cancelled = false;
    listMyOrgs()
      .then((orgs) => {
        if (cancelled) return;
        const selected = (orgId ? orgs.find((org) => org.id === orgId) : null) ?? orgs[0];
        if (selected?.name) setOrgName(selected.name);
      })
      .catch(() => {
        if (!cancelled) setOrgName('Organization');
      });
    return () => { cancelled = true; };
  }, [orgId]);

  const loadPolicies = useCallback(async () => {
    setPoliciesLoading(true);
    setPoliciesError(null);
    try {
      // With auto-select the cloud is unknown until detection, so fetch
      // policies across all providers (no provider filter).
      const requests: Promise<PolicyResponse[]>[] = [
        listPolicies({
          provider: cloudPref === 'auto' ? undefined : cloudPref,
          enabledOnly: false,
        }),
      ];
      if (userId) {
        requests.push(listPolicies({ createdBy: userId, enabledOnly: false }));
      }

      const results = await Promise.allSettled(requests);
      if (results.every((result) => result.status === 'rejected')) {
        throw new Error((results[0] as PromiseRejectedResult).reason?.message ?? 'Failed to load policies');
      }

      const seen = new Set<string>();
      const policies: PolicyResponse[] = [];
      for (const result of results) {
        if (result.status !== 'fulfilled') continue;
        for (const policy of result.value) {
          if (seen.has(policy.id)) continue;
          seen.add(policy.id);
          policies.push(policy);
        }
      }

      const providerPolicies = cloudPref === 'auto'
        ? policies
        : policies.filter((policy) => policy.provider === cloudPref);
      const orgPolicies = providerPolicies.filter(isOrgPolicy);
      const personalPolicies = providerPolicies.filter((policy) => !isOrgPolicy(policy));

      setObligatoryPolicies(
        orgPolicies
          .filter(isMandatoryPolicy)
          .map((policy) => toOrganizationPolicy(policy, false)),
      );
      setOptionalPolicies(
        orgPolicies
          .filter((policy) => !isMandatoryPolicy(policy))
          .map((policy) => toOrganizationPolicy(policy, true)),
      );
      setUserPolicies(personalPolicies.map(toUserPolicy));
    } catch (err) {
      setPoliciesError(err instanceof Error ? err.message : 'Failed to load policies');
      setObligatoryPolicies([]);
      setOptionalPolicies([]);
      setUserPolicies([]);
    } finally {
      setPoliciesLoading(false);
    }
  }, [cloudPref, userId]);

  useEffect(() => { loadPolicies(); }, [loadPolicies]);

  const toggleOptional = (id: string) =>
    setOptionalPolicies((prev) => prev.map((policy) =>
      policy.id === id ? { ...policy, enabled: !policy.enabled } : policy,
    ));

  const toggleUser = (id: string) =>
    setUserPolicies((prev) => prev.map((policy) =>
      policy.id === id ? { ...policy, enabled: !policy.enabled } : policy,
    ));

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Start New Pipeline</h1>
        <p className="text-sm text-muted-foreground mt-1">Configure repository and policy settings</p>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Globe className="w-5 h-5 text-accent" /> Repository
        </h2>
        <div className="space-y-4">
          <div>
            <label className="text-sm font-medium text-foreground block mb-1.5">GitHub Repository URL</label>
            <input
              value={repoUrl}
              onChange={(e) => setRepoUrl(e.target.value)}
              placeholder="https://github.com/org/repo"
              className="nephele-input w-full"
            />
          </div>
          <div>
            <label className="text-sm font-medium text-foreground block mb-1.5">Cloud Provider</label>
            <div className="flex gap-2 flex-wrap">
              <button
                onClick={() => setCloudPref('auto')}
                className={`px-4 py-2 rounded-lg text-sm font-medium transition-all flex items-center gap-1.5 ${
                  cloudPref === 'auto' ? 'nephele-gradient-cta text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                }`}
              >
                <Wand2 className="w-4 h-4" /> Auto-select
              </button>
              {(['aws', 'gcp', 'azure'] as const).map((cp) => (
                <button
                  key={cp}
                  onClick={() => setCloudPref(cp)}
                  className={`px-4 py-2 rounded-lg text-sm font-medium transition-all ${
                    cloudPref === cp ? 'nephele-gradient-cta text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                  }`}
                >
                  {cp === 'aws' ? 'AWS' : cp === 'gcp' ? 'Google Cloud' : 'Azure'}
                </button>
              ))}
            </div>
            <p className="text-xs text-muted-foreground mt-1.5">
              {cloudPref === 'auto'
                ? 'The pipeline will infer the cloud from the SDKs detected in your code (falls back to Azure if none).'
                : 'The pipeline will target this cloud.'}
            </p>
          </div>
        </div>
      </div>

      <div className="nephele-card">
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h2 className="text-lg font-semibold text-foreground flex items-center gap-2">
              <Lock className="w-5 h-5 text-destructive" /> Obligatory Policies
            </h2>
            <p className="text-xs text-muted-foreground mt-1 flex items-center gap-1">
              <Building2 className="w-3 h-3" /> Enabled by {orgName} - cannot be disabled
            </p>
          </div>
          <button
            onClick={loadPolicies}
            disabled={policiesLoading}
            className="p-2 rounded-lg text-muted-foreground hover:bg-gray-100 disabled:opacity-50"
            title="Refresh policies"
          >
            <RefreshCw className={`w-4 h-4 ${policiesLoading ? 'animate-spin' : ''}`} />
          </button>
        </div>

        {policiesError && (
          <div className="mb-3 flex items-center gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
            <AlertCircle className="w-4 h-4" />
            <span>{policiesError}</span>
          </div>
        )}

        <div className="space-y-2">
          {policiesLoading ? (
            <div className="flex items-center justify-center py-6 text-sm text-muted-foreground">
              <Loader2 className="w-4 h-4 animate-spin mr-2" /> Loading policies
            </div>
          ) : obligatoryPolicies.length === 0 ? (
            <p className="text-sm text-muted-foreground py-3">No mandatory organization policies.</p>
          ) : obligatoryPolicies.map((policy) => (
            <div key={policy.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50">
              <div>
                <p className="text-sm font-medium text-foreground">{policy.name}</p>
                <p className="text-xs text-muted-foreground">{policy.description}</p>
              </div>
              <div className="w-10 h-5 rounded-full bg-accent/30 flex items-center justify-end px-0.5 opacity-50 cursor-not-allowed">
                <div className="w-4 h-4 rounded-full bg-accent" />
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Building2 className="w-5 h-5 text-blue-500" /> Organization Optional Policies
        </h2>
        <div className="space-y-2">
          {policiesLoading ? (
            <div className="flex items-center justify-center py-6 text-sm text-muted-foreground">
              <Loader2 className="w-4 h-4 animate-spin mr-2" /> Loading policies
            </div>
          ) : optionalPolicies.length === 0 ? (
            <p className="text-sm text-muted-foreground py-3">No optional organization policies.</p>
          ) : optionalPolicies.map((policy) => (
            <div key={policy.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50/50">
              <div>
                <p className="text-sm font-medium text-foreground">{policy.name}</p>
                <p className="text-xs text-muted-foreground">{policy.description}</p>
              </div>
              <button
                onClick={() => toggleOptional(policy.id)}
                className={`w-10 h-5 rounded-full flex items-center px-0.5 transition-all ${
                  policy.enabled ? 'bg-accent justify-end' : 'bg-gray-300 justify-start'
                }`}
              >
                <div className="w-4 h-4 rounded-full bg-white shadow-sm" />
              </button>
            </div>
          ))}
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <User className="w-5 h-5 text-primary-600" /> My Policies
        </h2>
        <div className="space-y-2">
          {policiesLoading ? (
            <div className="flex items-center justify-center py-6 text-sm text-muted-foreground">
              <Loader2 className="w-4 h-4 animate-spin mr-2" /> Loading policies
            </div>
          ) : userPolicies.length === 0 ? (
            <p className="text-sm text-muted-foreground py-3">No personal policies available.</p>
          ) : userPolicies.map((policy) => (
            <div key={policy.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50/50">
              <div>
                <p className="text-sm font-medium text-foreground">{policy.name}</p>
                <p className="text-xs text-muted-foreground">{policy.description}</p>
              </div>
              <button
                onClick={() => toggleUser(policy.id)}
                className={`w-10 h-5 rounded-full flex items-center px-0.5 transition-all ${
                  policy.enabled ? 'bg-primary-600 justify-end' : 'bg-gray-300 justify-start'
                }`}
              >
                <div className="w-4 h-4 rounded-full bg-white shadow-sm" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {startError && (
        <div className="mb-3 flex items-center gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          <AlertCircle className="w-4 h-4" />
          <span>{startError}</span>
        </div>
      )}

      <div className="flex items-center justify-between">
        <button
          onClick={() => navigate('/dashboard')}
          className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors"
          disabled={starting}
        >
          Cancel
        </button>
        <button
          onClick={async () => {
            const url = repoUrl.trim();
            if (!url) {
              setStartError('Enter a GitHub repository URL first.');
              return;
            }
            setStartError(null);
            setStarting(true);
            try {
              // The policies the iac_security agent will enforce on this run:
              // every obligatory org policy + the optional org/user policies
              // the user left enabled. Sent as IDs (custom_policies) so the
              // backend evaluates exactly these, scoped to the org.
              const selectedPolicies = [
                ...obligatoryPolicies.map((p) => p.id),
                ...optionalPolicies.filter((p) => p.enabled).map((p) => p.id),
                ...userPolicies.filter((p) => p.enabled).map((p) => p.id),
              ];
              // Backend kicks off the full LangGraph pipeline run; we get
              // back the run_id and switch the wizard into "tracking a
              // live run" mode by routing every subsequent step under
              // /pipeline/:runId/...
              const res = await apiClient.startPipeline(url, {
                cloudProvider: cloudPref,
                customPolicies: selectedPolicies,
                orgId,
                userId,
              });
              window.scrollTo(0, 0);
              navigate(`/pipeline/${res.run_id}/source-analysis`);
            } catch (err) {
              const msg = err instanceof Error ? err.message : 'Failed to start pipeline.';
              setStartError(`${msg} — is the API reachable?`);
            } finally {
              setStarting(false);
            }
          }}
          disabled={starting || !repoUrl.trim()}
          className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {starting
            ? (<><Loader2 className="w-4 h-4 animate-spin" /> Starting…</>)
            : (<>Start Analysis <ChevronRight className="w-4 h-4" /></>)}
        </button>
      </div>
    </div>
  );
};

export default PipelineStep1;
