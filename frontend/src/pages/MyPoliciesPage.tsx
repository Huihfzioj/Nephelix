import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ScrollText,
  Plus,
  Code,
  Shield,
  Network,
  Lock,
  Settings,
  Search,
  ChevronRight,
} from 'lucide-react';
import { CodeBlock } from '../components/shared/CodeBlock';

// ── Mock policy data (Helexia-native, matches demo structure) ────────────────

type PolicyType = 'compliance' | 'network' | 'encryption' | 'custom';
type PolicyProfile = 'ALL' | 'STRICT' | 'STANDARD' | 'MINIMAL';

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
}

const MOCK_POLICIES: ManagedPolicy[] = [
  {
    id: 'mp_001',
    name: 'GDPR Data Residency',
    description: 'All data must reside in EU regions',
    type: 'compliance',
    profile: 'ALL',
    regoCode: 'package gdpr\ndefault allow = false\nallow {\n  input.region == "eu-west-1"\n}',
    enabled: true,
    version: '1.2.0',
    lastUpdated: '2026-03-15',
    createdBy: 'organization',
  },
  {
    id: 'mp_002',
    name: 'SOC2 Type II Compliance',
    description: 'Audit logging and encryption mandatory',
    type: 'compliance',
    profile: 'STANDARD',
    regoCode: 'package soc2\ndefault compliant = false\ncompliant {\n  input.encryption_enabled\n  input.audit_logging\n}',
    enabled: true,
    version: '2.0.1',
    lastUpdated: '2026-04-01',
    createdBy: 'organization',
  },
  {
    id: 'mp_003',
    name: 'No Public RDS',
    description: 'Block publicly accessible databases',
    type: 'network',
    profile: 'ALL',
    regoCode: 'package rds\ndefault deny = false\ndeny {\n  input.publicly_accessible == true\n}',
    enabled: true,
    version: '1.0.0',
    lastUpdated: '2026-04-10',
    createdBy: 'user',
  },
  {
    id: 'mp_004',
    name: 'Enforce Encryption at Rest',
    description: 'All storage must be encrypted at rest',
    type: 'encryption',
    profile: 'STRICT',
    regoCode: 'package encryption\ndefault compliant = false\ncompliant {\n  input.storage_encrypted\n}',
    enabled: true,
    version: '1.1.0',
    lastUpdated: '2026-02-28',
    createdBy: 'organization',
  },
  {
    id: 'mp_005',
    name: 'Lambda Reserved Concurrency',
    description: 'All Lambda functions must have reserved concurrency',
    type: 'custom',
    profile: 'STANDARD',
    regoCode: 'package lambda\ndefault compliant = false\ncompliant {\n  input.reserved_concurrency > 0\n}',
    enabled: false,
    version: '1.0.0',
    lastUpdated: '2026-04-12',
    createdBy: 'user',
  },
];

const PROFILES: PolicyProfile[] = ['ALL', 'STRICT', 'STANDARD', 'MINIMAL'];

// ── Icon map ─────────────────────────────────────────────────────────────────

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
  const [policies, setPolicies]           = useState(MOCK_POLICIES);
  const [selected, setSelected]           = useState<ManagedPolicy | null>(null);
  const [search, setSearch]               = useState('');
  const [activeProfile, setActiveProfile] = useState<PolicyProfile | 'ALL'>('ALL');

  const toggleEnabled = (id: string) => {
    setPolicies(prev => prev.map(p => (p.id === id ? { ...p, enabled: !p.enabled } : p)));
  };


  const filtered = policies.filter((p) => {
    const matchesSearch =
      p.name.toLowerCase().includes(search.toLowerCase()) ||
      p.description.toLowerCase().includes(search.toLowerCase());
    const matchesProfile = activeProfile === 'ALL' || p.profile === activeProfile || p.profile === 'ALL';
    return matchesSearch && matchesProfile;
  });

  return (
    <div className="space-y-6 animate-fadeIn">

      {/* ── Header ─────────────────────────────────────────────────────── */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">My Policies</h1>
          <p className="text-sm text-gray-500 mt-1">
            Manage organisational and custom security policies
          </p>
        </div>
        <button
          id="create-policy-btn"
          onClick={() => navigate('/policy-generation')}
          className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl
            bg-primary-600 text-white font-semibold text-sm shadow-md
            hover:bg-primary-700 active:scale-95 transition-all focus:outline-none
            focus:ring-2 focus:ring-primary-500 focus:ring-offset-2"
        >
          <Plus className="w-4 h-4" />
          Create Policy
        </button>
      </div>

      {/* ── Search ─────────────────────────────────────────────────────── */}
      <div className="relative max-w-sm">
        <Search className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-gray-400 pointer-events-none" />
        <input
          id="policy-search"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search policies…"
          className="w-full pl-9 pr-4 py-2 text-sm border border-gray-200 rounded-lg
            bg-white focus:outline-none focus:ring-2 focus:ring-primary-400
            focus:border-transparent placeholder-gray-400"
        />
      </div>

      {/* ── Profile filter tabs ─────────────────────────────────────────── */}
      <div className="flex gap-2 flex-wrap">
        {(['ALL', ...PROFILES.filter(p => p !== 'ALL')] as const).map((profile) => (
          <button
            key={profile}
            onClick={() => setActiveProfile(profile as PolicyProfile | 'ALL')}
            className={`px-3 py-1 rounded-full text-xs font-semibold transition-all
              ${activeProfile === profile
                ? 'bg-primary-600 text-white shadow-sm'
                : 'bg-gray-100 text-gray-500 hover:bg-gray-200'}`}
          >
            {profile}
          </button>
        ))}
      </div>

      {/* ── Content grid ───────────────────────────────────────────────── */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">

        {/* Policy list */}
        <div className="lg:col-span-2 space-y-3">
          {filtered.length === 0 ? (
            <div className="card-base text-center py-12">
              <ScrollText className="w-8 h-8 text-gray-200 mx-auto mb-3" />
              <p className="text-sm text-gray-400">No policies match your search</p>
            </div>
          ) : (
            filtered.map((policy) => (
              <div
                key={policy.id}
                role="button"
                tabIndex={0}
                onClick={() => setSelected(policy)}
                onKeyDown={(e) => e.key === 'Enter' && setSelected(policy)}
                className={`card-base p-4 cursor-pointer transition-all
                  focus:outline-none focus:ring-2 focus:ring-primary-400
                  ${selected?.id === policy.id
                    ? 'border-l-4 border-primary-500 bg-primary-50'
                    : 'hover:border-l-4 hover:border-gray-200 hover:shadow-md'}`}
              >
                <div className="flex items-center justify-between gap-4">
                  {/* Left — icon + text */}
                  <div className="flex items-center gap-3 min-w-0">
                    <div className={`w-9 h-9 rounded-lg flex items-center justify-center flex-shrink-0
                      ${TYPE_COLORS[policy.type]}`}>
                      {TYPE_ICONS[policy.type]}
                    </div>
                    <div className="min-w-0">
                      <p className="text-sm font-semibold text-gray-900 truncate">{policy.name}</p>
                      <p className="text-xs text-gray-400 truncate">{policy.description}</p>
                    </div>
                  </div>

                  {/* Right — badges + toggle + arrow */}
                  <div className="flex items-center gap-3 flex-shrink-0">
                    <span className="hidden sm:block text-xs font-medium text-gray-400">
                      {policy.profile}
                    </span>
                    <span className={`text-xs px-2 py-0.5 rounded-full font-semibold
                      ${policy.createdBy === 'organization'
                        ? 'bg-primary-100 text-primary-700'
                        : 'bg-gray-100 text-gray-600'}`}>
                      {policy.createdBy === 'organization' ? 'Org' : 'User'}
                    </span>
                    {/* Toggle pill */}
                    <div className={`w-8 h-4 rounded-full flex items-center px-0.5 ${policy.enabled ? 'bg-primary-500 justify-end' : 'bg-gray-300 justify-start'}`}
                      onClick={(e) => { e.stopPropagation(); toggleEnabled(policy.id); }}
                    >
                      <div className="w-3 h-3 rounded-full bg-white" />
                    </div>
                    <ChevronRight className="w-4 h-4 text-gray-300" />
                  </div>
                </div>
              </div>
            ))
          )}
        </div>

        {/* Detail panel */}
        <div className="card-base sticky top-20 self-start">
          {selected ? (
            <div className="space-y-4">
              {/* Header */}
              <div className="flex items-start gap-3">
                <div className={`w-10 h-10 rounded-lg flex items-center justify-center flex-shrink-0
                  ${TYPE_COLORS[selected.type]}`}>
                  {TYPE_ICONS[selected.type]}
                </div>
                <div>
                  <h3 className="font-semibold text-gray-900 leading-tight">{selected.name}</h3>
                  <p className="text-xs text-gray-400 mt-0.5">{selected.description}</p>
                </div>
              </div>

              {/* Meta */}
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-400">
                <span>v{selected.version}</span>
                <span>Updated {selected.lastUpdated}</span>
                <span className={`font-semibold ${
                  selected.enabled ? 'text-success-600' : 'text-gray-400'
                }`}>
                  {selected.enabled ? '● Active' : '○ Disabled'}
                </span>
              </div>

              <div className="border-t border-gray-100 pt-4">
                <p className="text-xs font-semibold text-gray-500 mb-2 flex items-center gap-1.5">
                  <Code className="w-3.5 h-3.5" /> Rego Code
                </p>
                <CodeBlock
                  code={selected.regoCode}
                  language="rego"
                  fileName="policy.rego"
                  showLineNumbers={false}
                  maxHeight="300px"
                />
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
