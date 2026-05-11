import React, { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ScrollText, Plus, Code, Shield, Network, Lock, Settings,
  Search, ChevronRight, Loader2, AlertCircle, RefreshCw,
  Trash2, Send, Building2, Check, X, ChevronDown, ChevronUp,
} from 'lucide-react';
import { CodeBlock } from '../components/shared/CodeBlock';
import {
  listPolicies, getPolicy, togglePolicy, deletePolicy,
  requestAdoption, listAdoptionRequests, reviewAdoptionRequest, acknowledgeRejection,
  adoptPolicyForOrg,
  makePolicyPersonal,
  updatePolicy,
  getAuthIds, isAdmin,
  type PolicyResponse, type PolicyAdoptionRequestResponse,
} from '../api/policyApi';

// ── Types ─────────────────────────────────────────────────────────────────────

type PolicyType    = 'compliance' | 'network' | 'encryption' | 'custom';
type PolicyProfile = 'ALL' | 'STRICT' | 'STANDARD' | 'MINIMAL';
type AdoptionStatus = 'none' | 'pending' | 'org_adopted' | 'rejected';

interface ManagedPolicy {
  id: string;
  name: string;
  description: string;
  type: PolicyType;
  profile: PolicyProfile;
  regoCode: string;
  enabled: boolean;
  version: string;
  lastUpdated: string;
  createdBy: 'organization' | 'user';
  adoptionStatus: AdoptionStatus;
  rawCreatedBy: string;
  rawTags: string;
  orgPolicyMode?: 'optional' | 'mandatory';
}

const PROFILES: PolicyProfile[] = ['ALL', 'STRICT', 'STANDARD', 'MINIMAL'];

// ── Helpers ───────────────────────────────────────────────────────────────────

function parseTags(raw: string | undefined): Record<string, string> {
  if (!raw) return {};
  return Object.fromEntries(
    raw.split(',').filter(Boolean).map((t) => {
      const idx = t.indexOf(':');
      return idx < 0 ? [t.trim(), ''] : [t.slice(0, idx).trim(), t.slice(idx + 1).trim()];
    })
  );
}

function getOrgPolicyMode(tags: Record<string, string>): 'optional' | 'mandatory' {
  if (
    tags.mandatory === 'true' ||
    tags.required === 'true' ||
    tags.canDisable === 'false' ||
    tags.disableable === 'false'
  ) {
    return 'mandatory';
  }
  return 'optional';
}

function serializeTags(tags: Record<string, string>): string {
  return Object.entries(tags)
    .map(([key, value]) => (value ? `${key}:${value}` : key))
    .join(',');
}

function applyOrgPolicyMode(raw: string, mode: 'optional' | 'mandatory'): string {
  const tags = parseTags(raw);
  if (mode === 'mandatory') {
    tags.mandatory = 'true';
    tags.canDisable = 'false';
  } else {
    tags.mandatory = 'false';
    tags.canDisable = 'true';
  }
  return serializeTags(tags);
}

function mapPolicy(p: PolicyResponse): ManagedPolicy {
  const tags = parseTags(p.tags);
  const validTypes: PolicyType[]    = ['compliance', 'network', 'encryption', 'custom'];
  const validProfiles: PolicyProfile[] = ['ALL', 'STRICT', 'STANDARD', 'MINIMAL'];
  const status = (p.adoption_status ?? 'none') as AdoptionStatus;
  const isOrg = status === 'org_adopted' || p.scope === 'org';
  return {
    id: p.id,
    name: p.name,
    description: p.description,
    type: validTypes.includes(tags.type as PolicyType) ? (tags.type as PolicyType) : 'custom',
    profile: validProfiles.includes(tags.profile as PolicyProfile)
      ? (tags.profile as PolicyProfile) : 'ALL',
    regoCode: '',
    enabled: p.enabled,
    version: String(p.version),
    lastUpdated: p.updated_at ? p.updated_at.slice(0, 10) : '',
    createdBy: isOrg ? 'organization' : 'user',
    adoptionStatus: status,
    rawCreatedBy: p.created_by,
    rawTags: p.tags ?? '',
    orgPolicyMode: isOrg ? getOrgPolicyMode(tags) : undefined,
  };
}

// ── Icon / colour maps ────────────────────────────────────────────────────────

const TYPE_ICONS: Record<PolicyType, React.ReactNode> = {
  compliance: <Shield className="w-4 h-4" />,
  network:    <Network className="w-4 h-4" />,
  encryption: <Lock className="w-4 h-4" />,
  custom:     <Settings className="w-4 h-4" />,
};

const TYPE_COLORS: Record<PolicyType, string> = {
  compliance: 'bg-primary-100 text-primary-600',
  network:    'bg-success-100 text-success-600',
  encryption: 'bg-warning-100 text-warning-600',
  custom:     'bg-danger-100 text-danger-600',
};

// ── Page ─────────────────────────────────────────────────────────────────────

const MyPoliciesPage: React.FC = () => {
  const navigate = useNavigate();

  const [policies, setPolicies]           = useState<ManagedPolicy[]>([]);
  const [selected, setSelected]           = useState<ManagedPolicy | null>(null);
  const [search, setSearch]               = useState('');
  const [activeProfile, setActiveProfile] = useState<PolicyProfile | 'ALL'>('ALL');
  const [loading, setLoading]             = useState(true);
  const [error, setError]                 = useState<string | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<string | null>(null);
  const [deletingId, setDeletingId]       = useState<string | null>(null);

  // Adoption
  const [adoptionRequests, setAdoptionRequests]   = useState<PolicyAdoptionRequestResponse[]>([]);
  const [requestsOpen, setRequestsOpen]           = useState(true);
  const [requestingId, setRequestingId]           = useState<string | null>(null);
  const [reviewingId, setReviewingId]             = useState<string | null>(null);
  const [adminNote, setAdminNote]                 = useState<Record<string, string>>({});
  const [reviewModes, setReviewModes]             = useState<Record<string, 'optional' | 'mandatory'>>({});
  const [acknowledgingId, setAcknowledgingId]     = useState<string | null>(null);
  const [updatingOrgModeId, setUpdatingOrgModeId] = useState<string | null>(null);
  const [convertingId, setConvertingId]           = useState<string | null>(null);

  const currentIsAdmin  = isAdmin();
  const { userId, orgId } = getAuthIds();

  // ── Data loading ──────────────────────────────────────────────────────────

  const loadPolicies = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);

      const requests: Promise<PolicyResponse[]>[] = [listPolicies()];
      if (userId) requests.push(listPolicies({ createdBy: userId }));

      const results = await Promise.allSettled(requests);
      const seen    = new Set<string>();
      const merged: PolicyResponse[] = [];
      for (const r of results) {
        if (r.status === 'fulfilled') {
          for (const p of r.value) {
            if (!seen.has(p.id)) { seen.add(p.id); merged.push(p); }
          }
        }
      }
      if (results.every((r) => r.status === 'rejected')) {
        throw new Error((results[0] as PromiseRejectedResult).reason?.message ?? 'Failed to load');
      }
      setPolicies(merged.map(mapPolicy));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load policies');
    } finally {
      setLoading(false);
    }
  }, [userId]);

  const loadAdoptionRequests = useCallback(async () => {
    if (!currentIsAdmin || !orgId) return;
    try {
      const reqs = await listAdoptionRequests(orgId);
      setAdoptionRequests(reqs);
    } catch {
      // non-fatal
    }
  }, [currentIsAdmin, orgId]);

  useEffect(() => { loadPolicies(); }, [loadPolicies]);
  useEffect(() => { loadAdoptionRequests(); }, [loadAdoptionRequests]);

  // ── Handlers ──────────────────────────────────────────────────────────────

  const handleSelect = async (policy: ManagedPolicy) => {
    setSelected(policy);
    if (!policy.regoCode) {
      setLoadingDetail(true);
      try {
        const detail  = await getPolicy(policy.id);
        const updated = { ...policy, regoCode: detail.rego_code };
        setSelected(updated);
        setPolicies((prev) => prev.map((p) => (p.id === policy.id ? updated : p)));
      } catch { /* keep panel open */ }
      finally { setLoadingDetail(false); }
    }
  };

  const canDelete = (policy: ManagedPolicy) =>
    policy.createdBy === 'user' || (policy.createdBy === 'organization' && currentIsAdmin);

  const handleDelete = async (id: string) => {
    setDeletingId(id);
    try {
      await deletePolicy(id);
      setPolicies((prev) => prev.filter((p) => p.id !== id));
      if (selected?.id === id) setSelected(null);
    } catch { /* leave in place */ }
    finally { setDeletingId(null); setPendingDelete(null); }
  };

  const toggleEnabled = async (id: string) => {
    const policy = policies.find((p) => p.id === id);
    if (!policy) return;
    const newEnabled = !policy.enabled;
    setPolicies((prev) => prev.map((p) => (p.id === id ? { ...p, enabled: newEnabled } : p)));
    if (selected?.id === id) setSelected((s) => s ? { ...s, enabled: newEnabled } : s);
    try {
      await togglePolicy(id, newEnabled);
    } catch {
      setPolicies((prev) => prev.map((p) => (p.id === id ? { ...p, enabled: !newEnabled } : p)));
      if (selected?.id === id) setSelected((s) => s ? { ...s, enabled: !newEnabled } : s);
    }
  };

  const handleOrgModeChange = async (id: string, mode: 'optional' | 'mandatory') => {
    const policy = policies.find((p) => p.id === id);
    if (!policy || policy.createdBy !== 'organization') return;
    setUpdatingOrgModeId(id);
    const nextTags = applyOrgPolicyMode(policy.rawTags, mode);
    try {
      await updatePolicy(id, { tags: nextTags });
      setPolicies((prev) => prev.map((p) =>
        p.id === id ? { ...p, rawTags: nextTags, orgPolicyMode: mode } : p
      ));
      if (selected?.id === id) {
        setSelected((s) => s ? { ...s, rawTags: nextTags, orgPolicyMode: mode } : s);
      }
    } catch {
      // non-fatal
    } finally {
      setUpdatingOrgModeId(null);
    }
  };

  const handleMakePersonal = async (id: string) => {
    setConvertingId(id);
    try {
      await makePolicyPersonal(id);
      setPolicies((prev) => prev.map((p) =>
        p.id === id
          ? { ...p, adoptionStatus: 'none', createdBy: 'user', orgPolicyMode: undefined, rawTags: '' }
          : p
      ));
      if (selected?.id === id) {
        setSelected((s) => s
          ? { ...s, adoptionStatus: 'none', createdBy: 'user', orgPolicyMode: undefined, rawTags: '' }
          : s
        );
      }
    } catch { /* non-fatal */ }
    finally { setConvertingId(null); }
  };

  const handleRequestAdoption = async (id: string) => {
    setRequestingId(id);
    try {
      if (currentIsAdmin) {
        const adopted = await adoptPolicyForOrg(id);
        const updated = mapPolicy(adopted);
        setPolicies((prev) => prev.map((p) =>
          p.id === id ? { ...p, ...updated, regoCode: p.regoCode } : p
        ));
        if (selected?.id === id) {
          setSelected((s) => s ? { ...s, ...updated, regoCode: s.regoCode } : s);
        }
      } else {
        await requestAdoption(id);
        setPolicies((prev) => prev.map((p) =>
          p.id === id ? { ...p, adoptionStatus: 'pending' } : p
        ));
        if (selected?.id === id) setSelected((s) => s ? { ...s, adoptionStatus: 'pending' } : s);
      }
    } catch { /* non-fatal */ }
    finally { setRequestingId(null); }
  };

  const handleReview = async (requestId: string, approved: boolean) => {
    setReviewingId(requestId);
    try {
      await reviewAdoptionRequest(
        requestId,
        approved,
        adminNote[requestId],
        reviewModes[requestId] ?? 'optional',
      );
      const req = adoptionRequests.find((r) => r.id === requestId);
      if (req) {
        setPolicies((prev) => prev.map((p) =>
          p.id === req.policy_id
            ? { ...p, adoptionStatus: approved ? 'org_adopted' : 'rejected', createdBy: approved ? 'organization' : p.createdBy }
            : p
        ));
        if (selected?.id === req.policy_id) {
          setSelected((s) => s ? { ...s, adoptionStatus: approved ? 'org_adopted' : 'rejected' } : s);
        }
      }
      setAdoptionRequests((prev) => prev.filter((r) => r.id !== requestId));
    } catch { /* non-fatal */ }
    finally { setReviewingId(null); }
  };

  const handleAcknowledge = async (policyId: string, keep: boolean) => {
    setAcknowledgingId(policyId);
    try {
      await acknowledgeRejection(policyId, keep);
      if (keep) {
        setPolicies((prev) => prev.map((p) =>
          p.id === policyId ? { ...p, adoptionStatus: 'none' } : p
        ));
        if (selected?.id === policyId) setSelected((s) => s ? { ...s, adoptionStatus: 'none' } : s);
      } else {
        setPolicies((prev) => prev.filter((p) => p.id !== policyId));
        if (selected?.id === policyId) setSelected(null);
      }
    } catch { /* non-fatal */ }
    finally { setAcknowledgingId(null); }
  };

  // ── Filtering ─────────────────────────────────────────────────────────────

  const filtered = policies.filter((p) => {
    const matchesSearch =
      p.name.toLowerCase().includes(search.toLowerCase()) ||
      p.description.toLowerCase().includes(search.toLowerCase());
    const matchesProfile =
      activeProfile === 'ALL' || p.profile === activeProfile || p.profile === 'ALL';
    return matchesSearch && matchesProfile;
  });

  // ── Render ────────────────────────────────────────────────────────────────

  return (
    <div className="space-y-6 animate-fadeIn">

      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">My Policies</h1>
          <p className="text-sm text-gray-500 mt-1">Manage organisational and custom security policies</p>
        </div>
        <div className="flex items-center gap-3">
          <button onClick={loadPolicies} disabled={loading}
            className="p-2 rounded-lg border border-gray-200 text-gray-400 hover:text-gray-600 hover:bg-gray-50 transition-colors disabled:opacity-50"
            title="Refresh">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          </button>
          <button onClick={() => navigate('/policy-generation')}
            className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-primary-600 text-white font-semibold text-sm shadow-md hover:bg-primary-700 active:scale-95 transition-all">
            <Plus className="w-4 h-4" /> Create Policy
          </button>
        </div>
      </div>

      {/* Search */}
      <div className="relative max-w-sm">
        <Search className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-gray-400 pointer-events-none" />
        <input value={search} onChange={(e) => setSearch(e.target.value)}
          placeholder="Search policies…"
          className="w-full pl-9 pr-4 py-2 text-sm border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-primary-400 placeholder-gray-400" />
      </div>

      {/* Profile filter */}
      <div className="flex gap-2 flex-wrap">
        {(['ALL', ...PROFILES.filter((p) => p !== 'ALL')] as const).map((profile) => (
          <button key={profile} onClick={() => setActiveProfile(profile as PolicyProfile | 'ALL')}
            className={`px-3 py-1 rounded-full text-xs font-semibold transition-all
              ${activeProfile === profile ? 'bg-primary-600 text-white' : 'bg-gray-100 text-gray-500 hover:bg-gray-200'}`}>
            {profile}
          </button>
        ))}
      </div>

      {/* Error */}
      {error && (
        <div className="flex items-center gap-3 p-4 bg-danger-50 border border-danger-200 rounded-xl text-danger-700 text-sm">
          <AlertCircle className="w-4 h-4 flex-shrink-0" />
          <span>{error}</span>
          <button onClick={loadPolicies} className="ml-auto font-medium underline text-xs">Retry</button>
        </div>
      )}

      {/* Admin: pending adoption requests */}
      {currentIsAdmin && adoptionRequests.length > 0 && (
        <div className="card-base">
          <button
            onClick={() => setRequestsOpen((o) => !o)}
            className="w-full flex items-center justify-between text-sm font-semibold text-gray-700 mb-1"
          >
            <span className="flex items-center gap-2">
              <Building2 className="w-4 h-4 text-primary-500" />
              Pending adoption requests
              <span className="bg-primary-100 text-primary-700 text-xs font-bold px-2 py-0.5 rounded-full">
                {adoptionRequests.length}
              </span>
            </span>
            {requestsOpen ? <ChevronUp className="w-4 h-4 text-gray-400" /> : <ChevronDown className="w-4 h-4 text-gray-400" />}
          </button>

          {requestsOpen && (
            <div className="mt-3 space-y-3">
              {adoptionRequests.map((req) => (
                <div key={req.id} className="p-3 bg-gray-50 rounded-lg border border-gray-200 space-y-2">
                  <div className="flex items-start justify-between gap-3">
                    <div>
                      <p className="text-sm font-semibold text-gray-900">{req.policy_name}</p>
                      <p className="text-xs text-gray-500">Requested by <span className="font-medium">{req.requester_email}</span></p>
                    </div>
                    <span className="text-xs text-gray-400 flex-shrink-0">{req.created_at.slice(0, 10)}</span>
                  </div>
                  <input
                    placeholder="Optional note for the requester…"
                    value={adminNote[req.id] ?? ''}
                    onChange={(e) => setAdminNote((n) => ({ ...n, [req.id]: e.target.value }))}
                    className="w-full text-xs px-2 py-1.5 border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-1 focus:ring-primary-400 placeholder-gray-400"
                  />
                  <div className="grid grid-cols-2 gap-2">
                    <button
                      onClick={() => setReviewModes((m) => ({ ...m, [req.id]: 'optional' }))}
                      className={`text-xs px-2 py-1.5 rounded-lg border text-left transition-all ${
                        (reviewModes[req.id] ?? 'optional') === 'optional'
                          ? 'border-primary-300 bg-primary-50'
                          : 'border-gray-200 hover:border-primary-300'}`}
                    >
                      <p className="font-semibold text-gray-900">Optional</p>
                      <p className="text-gray-500">Members can disable it.</p>
                    </button>
                    <button
                      onClick={() => setReviewModes((m) => ({ ...m, [req.id]: 'mandatory' }))}
                      className={`text-xs px-2 py-1.5 rounded-lg border text-left transition-all ${
                        (reviewModes[req.id] ?? 'optional') === 'mandatory'
                          ? 'border-primary-300 bg-primary-50'
                          : 'border-gray-200 hover:border-primary-300'}`}
                    >
                      <p className="font-semibold text-gray-900">Mandatory</p>
                      <p className="text-gray-500">Always enforced.</p>
                    </button>
                  </div>
                  <div className="flex gap-2">
                    <button
                      onClick={() => handleReview(req.id, true)}
                      disabled={reviewingId === req.id}
                      className="flex-1 flex items-center justify-center gap-1 py-1.5 rounded-lg bg-success-600 text-white text-xs font-semibold hover:bg-success-700 disabled:opacity-50"
                    >
                      {reviewingId === req.id ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
                      Approve
                    </button>
                    <button
                      onClick={() => handleReview(req.id, false)}
                      disabled={reviewingId === req.id}
                      className="flex-1 flex items-center justify-center gap-1 py-1.5 rounded-lg bg-danger-600 text-white text-xs font-semibold hover:bg-danger-700 disabled:opacity-50"
                    >
                      {reviewingId === req.id ? <Loader2 className="w-3 h-3 animate-spin" /> : <X className="w-3 h-3" />}
                      Reject
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Main grid */}
      <div className="grid grid-cols-1 lg:grid-cols-4 gap-6">

        {/* Policy list */}
        <div className="lg:col-span-2 space-y-2">
          {loading ? (
            <div className="card-base text-center py-12">
              <Loader2 className="w-6 h-6 text-primary-400 animate-spin mx-auto mb-3" />
              <p className="text-sm text-gray-400">Loading policies…</p>
            </div>
          ) : filtered.length === 0 ? (
            <div className="card-base text-center py-12">
              <ScrollText className="w-8 h-8 text-gray-200 mx-auto mb-3" />
              <p className="text-sm text-gray-400">
                {policies.length === 0 ? 'No policies yet — create one!' : 'No policies match your search'}
              </p>
            </div>
          ) : (
            filtered.map((policy) => (
              <div key={policy.id} role="button" tabIndex={0}
                onClick={() => handleSelect(policy)}
                onKeyDown={(e) => e.key === 'Enter' && handleSelect(policy)}
                className={`card-base p-3 cursor-pointer transition-all focus:outline-none focus:ring-2 focus:ring-primary-400
                  ${selected?.id === policy.id
                    ? 'border-l-4 border-primary-500 bg-primary-50'
                    : 'hover:border-l-4 hover:border-gray-200 hover:shadow-md'}`}
              >
                <div className="flex items-center justify-between gap-4">
                  {/* Icon + text */}
                  <div className="flex items-center gap-3 min-w-0">
                    <div className={`w-9 h-9 rounded-lg flex items-center justify-center flex-shrink-0 ${TYPE_COLORS[policy.type]}`}>
                      {TYPE_ICONS[policy.type]}
                    </div>
                    <div className="min-w-0">
                      <p className="text-sm font-semibold text-gray-900 truncate">{policy.name}</p>
                      <p className="text-xs text-gray-400 truncate">{policy.description}</p>
                    </div>
                  </div>

                  {/* Controls */}
                  <div className="flex items-center gap-2 flex-shrink-0" onClick={(e) => e.stopPropagation()}>
                    {/* Adoption status badge */}
                    {policy.adoptionStatus === 'pending' && (
                      <span className="text-xs px-2 py-0.5 rounded-full font-semibold bg-warning-100 text-warning-700">Pending</span>
                    )}
                    {policy.adoptionStatus === 'rejected' && (
                      <span className="text-xs px-2 py-0.5 rounded-full font-semibold bg-danger-100 text-danger-700">Rejected</span>
                    )}

                    {/* Org / User badge */}
                    <span className={`text-xs px-2 py-0.5 rounded-full font-semibold
                      ${policy.createdBy === 'organization'
                        ? 'bg-primary-100 text-primary-700'
                        : 'bg-gray-100 text-gray-600'}`}>
                      {policy.createdBy === 'organization' ? 'Org' : 'User'}
                    </span>


                    {/* Request / Adopt for org button */}
                    {policy.createdBy === 'user' && policy.adoptionStatus === 'none' && (
                      currentIsAdmin ? (
                        <button
                          onClick={() => handleRequestAdoption(policy.id)}
                          disabled={requestingId === policy.id}
                          className="p-1 rounded text-gray-300 hover:text-primary-500 hover:bg-primary-50 transition-colors"
                          title="Adopt for org"
                        >
                          {requestingId === policy.id
                            ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            : <Building2 className="w-3.5 h-3.5" />}
                        </button>
                      ) : (
                        <button
                          onClick={() => handleRequestAdoption(policy.id)}
                          disabled={requestingId === policy.id}
                          className="p-1 rounded text-gray-300 hover:text-primary-500 hover:bg-primary-50 transition-colors"
                          title="Request org adoption"
                        >
                          {requestingId === policy.id
                            ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            : <Send className="w-3.5 h-3.5" />}
                        </button>
                      )
                    )}

                    {/* Toggle */}
                    <div
                      className={`w-8 h-4 rounded-full flex items-center px-0.5 cursor-pointer
                        ${policy.enabled ? 'bg-primary-500 justify-end' : 'bg-gray-300 justify-start'}`}
                      onClick={() => toggleEnabled(policy.id)}
                    >
                      <div className="w-3 h-3 rounded-full bg-white" />
                    </div>

                    {/* Delete */}
                    {canDelete(policy) && (
                      pendingDelete === policy.id ? (
                        <div className="flex items-center gap-1">
                          <button onClick={() => handleDelete(policy.id)} disabled={deletingId === policy.id}
                            className="text-xs px-2 py-0.5 rounded bg-danger-600 text-white font-semibold hover:bg-danger-700 disabled:opacity-50">
                            {deletingId === policy.id ? '…' : 'Yes'}
                          </button>
                          <button onClick={() => setPendingDelete(null)}
                            className="text-xs px-2 py-0.5 rounded bg-gray-100 text-gray-600 font-semibold hover:bg-gray-200">
                            No
                          </button>
                        </div>
                      ) : (
                        <button onClick={() => setPendingDelete(policy.id)}
                          className="p-1 rounded text-gray-300 hover:text-danger-500 hover:bg-danger-50 transition-colors"
                          title="Delete policy">
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      )
                    )}

                    <ChevronRight className="w-4 h-4 text-gray-300" />
                  </div>
                </div>
              </div>
            ))
          )}
        </div>

        {/* Detail panel */}
        <div className="card-base sticky top-20 self-start lg:col-span-2">
          {selected ? (
            <div className="space-y-4">
              {/* Header */}
              <div className="flex items-start gap-3">
                <div className={`w-10 h-10 rounded-lg flex items-center justify-center flex-shrink-0 ${TYPE_COLORS[selected.type]}`}>
                  {TYPE_ICONS[selected.type]}
                </div>
                <div className="min-w-0">
                  <h3 className="font-semibold text-gray-900 leading-tight break-words">{selected.name}</h3>
                  <p className="text-xs text-gray-400 mt-0.5 break-words">{selected.description}</p>
                </div>
              </div>

              {/* Meta */}
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-400">
                <span>v{selected.version}</span>
                {selected.lastUpdated && <span>Updated {selected.lastUpdated}</span>}
                <span className={`font-semibold ${selected.enabled ? 'text-success-600' : 'text-gray-400'}`}>
                  {selected.enabled ? '● Active' : '○ Disabled'}
                </span>
                {currentIsAdmin && selected.createdBy === 'organization' && selected.orgPolicyMode && (
                  <span className="font-semibold text-primary-600">{selected.orgPolicyMode === 'mandatory' ? 'Mandatory' : 'Optional'}</span>
                )}
              </div>

              {currentIsAdmin && selected.createdBy === 'organization' && (
                <div className="flex items-center justify-between gap-3 rounded-lg border border-gray-100 bg-gray-50 px-3 py-2">
                  <div>
                    <p className="text-xs font-semibold text-gray-700">Ownership</p>
                    <p className="text-xs text-gray-400">Convert this org policy back to personal.</p>
                  </div>
                  <button
                    onClick={() => handleMakePersonal(selected.id)}
                    disabled={convertingId === selected.id}
                    className="text-xs px-3 py-1.5 rounded-lg bg-gray-100 text-gray-700 font-semibold hover:bg-gray-200 disabled:opacity-50"
                  >
                    {convertingId === selected.id ? 'Converting…' : 'Make Personal'}
                  </button>
                </div>
              )}

              {currentIsAdmin && selected.createdBy === 'organization' && selected.orgPolicyMode && (
                <div className="flex items-center justify-between gap-3 rounded-lg border border-gray-100 bg-gray-50 px-3 py-2">
                  <div>
                    <p className="text-xs font-semibold text-gray-700">Org enforcement</p>
                    <p className="text-xs text-gray-400">Choose whether this policy is mandatory or optional.</p>
                  </div>
                  <div className="flex items-center gap-1">
                    <button
                      onClick={() => handleOrgModeChange(selected.id, 'mandatory')}
                      disabled={updatingOrgModeId === selected.id}
                      className={`text-[10px] px-2 py-0.5 rounded-full border font-semibold transition-colors ${
                        selected.orgPolicyMode === 'mandatory'
                          ? 'border-primary-400 bg-primary-50 text-primary-700'
                          : 'border-gray-200 text-gray-500 hover:border-primary-300'}`}
                      title="Make policy mandatory"
                    >
                      Mandatory
                    </button>
                    <button
                      onClick={() => handleOrgModeChange(selected.id, 'optional')}
                      disabled={updatingOrgModeId === selected.id}
                      className={`text-[10px] px-2 py-0.5 rounded-full border font-semibold transition-colors ${
                        selected.orgPolicyMode === 'optional'
                          ? 'border-primary-400 bg-primary-50 text-primary-700'
                          : 'border-gray-200 text-gray-500 hover:border-primary-300'}`}
                      title="Make policy optional"
                    >
                      Optional
                    </button>
                  </div>
                </div>
              )}

              {/* Rejection handling */}
              {selected.adoptionStatus === 'rejected' && selected.createdBy === 'user' && (
                <div className="p-3 bg-danger-50 border border-danger-200 rounded-lg space-y-2">
                  <p className="text-xs font-semibold text-danger-700">Org adoption was rejected</p>
                  <p className="text-xs text-gray-600">
                    What would you like to do with this policy?
                  </p>
                  <div className="flex gap-2">
                    <button
                      onClick={() => handleAcknowledge(selected.id, true)}
                      disabled={acknowledgingId === selected.id}
                      className="flex-1 py-1.5 rounded-lg bg-gray-100 text-gray-700 text-xs font-semibold hover:bg-gray-200 disabled:opacity-50"
                    >
                      {acknowledgingId === selected.id ? '…' : 'Keep as Personal'}
                    </button>
                    <button
                      onClick={() => handleAcknowledge(selected.id, false)}
                      disabled={acknowledgingId === selected.id}
                      className="flex-1 py-1.5 rounded-lg bg-danger-600 text-white text-xs font-semibold hover:bg-danger-700 disabled:opacity-50"
                    >
                      {acknowledgingId === selected.id ? '…' : 'Delete Policy'}
                    </button>
                  </div>
                </div>
              )}

              {/* Rego code */}
              <div className="border-t border-gray-100 pt-4">
                <p className="text-xs font-semibold text-gray-500 mb-2 flex items-center gap-1.5">
                  <Code className="w-3.5 h-3.5" /> Rego Code
                </p>
                {loadingDetail ? (
                  <div className="flex items-center justify-center h-24 text-gray-400">
                    <Loader2 className="w-5 h-5 animate-spin" />
                  </div>
                ) : selected.regoCode ? (
                  <CodeBlock code={selected.regoCode} language="rego" fileName="policy.rego" showLineNumbers={false} maxHeight="300px" />
                ) : (
                  <p className="text-xs text-gray-400 italic">No Rego code available</p>
                )}
              </div>
            </div>
          ) : (
            <div className="text-center py-12">
              <ScrollText className="w-8 h-8 text-gray-200 mx-auto mb-3" />
              <p className="text-sm text-gray-400">Select a policy to view details</p>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

export default MyPoliciesPage;
