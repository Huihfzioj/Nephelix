import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Loader2, FileCode, Plus, X, Check, AlertCircle, Send } from 'lucide-react';
import { CodeBlock } from '../components/shared/CodeBlock';

// ── Types ────────────────────────────────────────────────────────────────────

type PolicyType = 'iam' | 'resource_tags' | 'encryption' | 'network' | 'compliance' | 'custom';

const POLICY_TYPES: { value: PolicyType; label: string }[] = [
  { value: 'iam',          label: 'IAM Policies'      },
  { value: 'resource_tags',label: 'Resource Tags'     },
  { value: 'encryption',   label: 'Encryption Policy' },
  { value: 'network',      label: 'Network Policy'    },
  { value: 'compliance',   label: 'Compliance Policy' },
  { value: 'custom',       label: 'Custom Policy'     },
];

const TEMPLATES = [
  {
    id: 'pt1', name: 'Read-Only S3 Access', category: 'common',
    description: 'Grants read-only access to a specific S3 bucket',
    code: `package s3_read_only

import future.keywords.if

default allow := false

allow if {
  input.action == "s3:GetObject"
  startswith(input.resource, "arn:aws:s3:::bucket-name")
}`,
  },
  {
    id: 'pt2', name: 'Enforce Encryption', category: 'security',
    description: 'Denies unencrypted uploads to S3',
    code: `package enforce_encryption

import future.keywords.if

default deny := false

deny if {
  not input.encryption_enabled
}`,
  },
  {
    id: 'pt3', name: 'Cost Optimisation Tags', category: 'cost',
    description: 'Requires cost allocation tags on all resources',
    code: `package cost_tags

import future.keywords.if

default deny := false

deny if {
  not input.tags["CostCenter"]
}`,
  },
  {
    id: 'pt4', name: 'Network Isolation', category: 'security',
    description: 'Restricts resource creation to specific VPCs',
    code: `package network_isolation

import future.keywords.if

default deny := false

deny if {
  input.public_access == true
}`,
  },
];


const MOCK_GENERATED = `package generated_policy

import future.keywords.if
import future.keywords.contains

default allow := false

# Allow only EU region deployments
allow if {
  input.region == "eu-west-1"
  input.encryption_enabled == true
  input.tags["CostCenter"]
}

# Deny public access
deny contains msg if {
  input.public_access == true
  msg := "Public access is not allowed"
}

# Require MFA for sensitive actions
require_mfa if {
  input.action in {"s3:DeleteObject", "iam:DeleteRole"}
}`;

// ── Shared styles (mirror demo's nephele-* classes) ───────────────────────────

const card  = 'bg-white rounded-xl border border-gray-200 shadow-sm p-6';
const inp   = 'w-full px-3 py-2 text-sm border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-primary-400 focus:border-transparent placeholder-gray-400';
const btnPrimary = 'inline-flex items-center justify-center gap-2 px-6 py-3 rounded-full text-sm font-semibold text-white bg-gradient-to-r from-primary-600 to-primary-500 shadow-md hover:brightness-110 active:scale-95 transition-all disabled:opacity-50';

// ── Page ─────────────────────────────────────────────────────────────────────

const PolicyGenerationPage: React.FC = () => {
  const navigate = useNavigate();

  // Config state (mirrors demo's useAppStore policyConfig)
  const [policyType,    setPolicyType]    = useState<PolicyType>('iam');
  const [policyName,    setPolicyName]    = useState('');
  const [description,   setDescription]  = useState('');
  const [principalType, setPrincipalType] = useState<'user' | 'role' | 'service'>('user');
  const [effect,        setEffect]        = useState<'allow' | 'deny'>('allow');
  const [conditions,    setConditions]    = useState<{ key: string; value: string }[]>([]);

  // Flow state
  const [code,                setCode]                = useState(MOCK_GENERATED);
  const [isGenerating,        setIsGenerating]        = useState(false);
  const [showTemplates,       setShowTemplates]       = useState(false);
  const [generatedMode,       setGeneratedMode]       = useState<'llm' | 'custom' | null>(null);
  const [customCode,          setCustomCode]          = useState('');
  const [isValidating,        setIsValidating]        = useState(false);
  const [validationResult,    setValidationResult]    = useState<{ valid: boolean; message: string } | null>(null);
  const [enabledForUser,      setEnabledForUser]      = useState(false);
  const [requestedOrg,        setRequestedOrg]        = useState(false);
  const [orgStatus,           setOrgStatus]           = useState<'pending' | 'approved' | 'rejected' | null>(null);

  const handleGenerate = () => {
    setIsGenerating(true);
    setTimeout(() => { setCode(MOCK_GENERATED); setIsGenerating(false); }, 1500);
  };

  const handleGenerateWithLLM = () => { setGeneratedMode('llm'); handleGenerate(); };
  const handleCustomPolicy    = () => { setGeneratedMode('custom'); };

  const validatePolicy = () => {
    setIsValidating(true);
    setTimeout(() => {
      setValidationResult({ valid: true, message: 'Policy validation passed. All syntax and security checks completed successfully.' });
      setIsValidating(false);
    }, 1500);
  };

  const requestOrganisationalAdoption = () => {
    setRequestedOrg(true);
    setOrgStatus('pending');
    setTimeout(() => setOrgStatus(Math.random() > 0.3 ? 'approved' : 'rejected'), 3000);
  };

  const resetFlow = () => {
    setGeneratedMode(null); setCustomCode(''); setValidationResult(null);
    setEnabledForUser(false); setRequestedOrg(false); setOrgStatus(null);
  };

  return (
    <div className="space-y-6 animate-fadeIn">

      {/* ── Header ─────────────────────────────────────────────────────── */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Policy Generation</h1>
          <p className="text-sm text-gray-500 mt-1">Create and configure security policies</p>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={() => setShowTemplates(s => !s)}
            className="border border-gray-300 text-gray-600 px-4 py-2 rounded-lg text-sm font-medium hover:bg-gray-50 transition-colors"
          >
            {showTemplates ? 'Hide Templates' : 'View Templates'}
          </button>
          <button
            onClick={() => navigate('/policies')}
            className="border border-gray-300 text-gray-600 px-4 py-2 rounded-lg text-sm font-medium hover:bg-gray-50 transition-colors"
          >
            ← Back to Policies
          </button>
        </div>
      </div>

      {/* ── Templates ──────────────────────────────────────────────────── */}
      {showTemplates && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {TEMPLATES.map(t => (
            <div
              key={t.id}
              className={`${card} cursor-pointer hover:shadow-md transition-shadow`}
              onClick={() => { setCode(t.code); setShowTemplates(false); }}
            >
              <div className="flex items-center justify-between mb-2">
                <span className="text-sm font-semibold text-gray-900">{t.name}</span>
                <span className="text-xs px-2 py-0.5 rounded-full bg-primary-100 text-primary-700 capitalize font-medium">{t.category}</span>
              </div>
              <p className="text-xs text-gray-500">{t.description}</p>
            </div>
          ))}
        </div>
      )}

      {/* ── Mode selection ─────────────────────────────────────────────── */}
      {!generatedMode && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <button
            onClick={handleGenerateWithLLM}
            className={`${card} border-2 border-primary-100 hover:border-primary-400 transition-colors cursor-pointer text-left`}
          >
            <div className="flex items-center gap-3 mb-3">
              <div className="w-10 h-10 rounded-lg bg-primary-100 flex items-center justify-center">
                <FileCode className="w-5 h-5 text-primary-600" />
              </div>
              <h3 className="text-lg font-semibold text-gray-900">LLM-Generated Policy</h3>
            </div>
            <p className="text-sm text-gray-500 mb-4">
              Use AI to generate a policy based on your configuration and best practices
            </p>
            <span className="inline-block px-3 py-1 rounded-full bg-primary-100 text-primary-600 text-xs font-medium">Recommended</span>
          </button>

          <button
            onClick={handleCustomPolicy}
            className={`${card} border-2 border-gray-200 hover:border-gray-400 transition-colors cursor-pointer text-left`}
          >
            <div className="flex items-center gap-3 mb-3">
              <div className="w-10 h-10 rounded-lg bg-gray-100 flex items-center justify-center">
                <FileCode className="w-5 h-5 text-gray-600" />
              </div>
              <h3 className="text-lg font-semibold text-gray-900">Write Custom Policy</h3>
            </div>
            <p className="text-sm text-gray-500 mb-4">
              Write your own policy from scratch with full control over the definition
            </p>
            <span className="inline-block px-3 py-1 rounded-full bg-gray-100 text-gray-500 text-xs font-medium">Advanced</span>
          </button>
        </div>
      )}

      {/* ── Generation interface ───────────────────────────────────────── */}
      {generatedMode && !validationResult && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">

          {/* Config / Editor panel */}
          <div className={card + ' space-y-5'}>
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-bold text-gray-900">
                {generatedMode === 'llm' ? 'Policy Configuration' : 'Custom Policy Editor'}
              </h2>
              <button
                onClick={() => { setGeneratedMode(null); setCustomCode(''); setValidationResult(null); }}
                className="text-xs text-gray-400 hover:text-gray-700"
              >
                Change mode
              </button>
            </div>

            {/* LLM form */}
            {generatedMode === 'llm' && (
              <div className="space-y-4">

                {/* Policy type */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Policy Type</label>
                  <div className="grid grid-cols-2 gap-2">
                    {POLICY_TYPES.map(pt => (
                      <button
                        key={pt.value}
                        onClick={() => setPolicyType(pt.value)}
                        className={`p-2.5 rounded-lg text-xs font-medium border transition-colors ${policyType === pt.value ? 'border-primary-400 bg-primary-50 text-primary-700' : 'border-gray-200 text-gray-500 hover:border-gray-400'}`}
                      >
                        {pt.label}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Name */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Policy Name</label>
                  <input className={inp} value={policyName} onChange={e => setPolicyName(e.target.value)} placeholder="e.g., S3ReadOnlyAccess" />
                </div>

                {/* Description */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Description</label>
                  <textarea className={`${inp} h-20 resize-none`} value={description} onChange={e => setDescription(e.target.value)} placeholder="Describe the purpose of this policy..." />
                </div>

                {/* IAM-specific fields */}
                {policyType === 'iam' && (
                  <>
                    <div>
                      <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Principal Type</label>
                      <select className={inp} value={principalType} onChange={e => setPrincipalType(e.target.value as typeof principalType)}>
                        <option value="user">User</option>
                        <option value="role">Role</option>
                        <option value="service">Service</option>
                      </select>
                    </div>

                    <div>
                      <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Effect</label>
                      <div className="flex gap-2">
                        {(['allow', 'deny'] as const).map(e => (
                          <button
                            key={e}
                            onClick={() => setEffect(e)}
                            className={`flex-1 p-2.5 rounded-lg text-sm font-medium border transition-colors capitalize ${effect === e
                              ? e === 'allow' ? 'border-success-400 bg-success-50 text-success-700' : 'border-danger-400 bg-danger-50 text-danger-700'
                              : 'border-gray-200 text-gray-500 hover:border-gray-400'}`}
                          >
                            {e}
                          </button>
                        ))}
                      </div>
                    </div>

                    <div>
                      <div className="flex items-center justify-between mb-1.5">
                        <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider">Conditions</label>
                        <button onClick={() => setConditions(c => [...c, { key: '', value: '' }])} className="text-primary-600 text-xs flex items-center gap-1 hover:underline">
                          <Plus className="w-3 h-3" /> Add
                        </button>
                      </div>
                      {conditions.map((c, i) => (
                        <div key={i} className="flex gap-2 mb-2">
                          <input className={`${inp} flex-1`} placeholder="Key"   value={c.key}   onChange={e => { const n = [...conditions]; n[i].key   = e.target.value; setConditions(n); }} />
                          <input className={`${inp} flex-1`} placeholder="Value" value={c.value} onChange={e => { const n = [...conditions]; n[i].value = e.target.value; setConditions(n); }} />
                          <button onClick={() => setConditions(conditions.filter((_, j) => j !== i))} className="p-2 hover:bg-gray-100 rounded-lg">
                            <X className="w-4 h-4 text-gray-400" />
                          </button>
                        </div>
                      ))}
                    </div>
                  </>
                )}

                <button onClick={handleGenerate} disabled={isGenerating} className={`w-full ${btnPrimary}`}>
                  {isGenerating ? <><Loader2 className="w-4 h-4 animate-spin" /> Generating…</> : <><FileCode className="w-4 h-4" /> Generate Policy</>}
                </button>
              </div>
            )}

            {/* Custom editor */}
            {generatedMode === 'custom' && (
              <div className="space-y-4">
                <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Policy Code</label>
                <textarea
                  className={`${inp} h-80 font-mono text-sm resize-none`}
                  value={customCode}
                  onChange={e => setCustomCode(e.target.value)}
                  placeholder="# Write your Rego policy here...&#10;package my_policy&#10;&#10;import future.keywords.if&#10;&#10;default allow := false"
                />
                <button
                  onClick={() => { setCode(customCode); validatePolicy(); }}
                  disabled={!customCode.trim()}
                  className={`w-full ${btnPrimary}`}
                >
                  {isValidating ? <><Loader2 className="w-4 h-4 animate-spin" /> Validating…</> : 'Validate Policy'}
                </button>
              </div>
            )}
          </div>

          {/* Code preview panel */}
          {!isGenerating && (
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <h2 className="text-lg font-bold text-gray-900">Preview</h2>
                {generatedMode === 'llm' && code && (
                  <button onClick={validatePolicy} disabled={isValidating} className="text-xs font-medium px-3 py-1.5 rounded-lg border border-success-300 text-success-700 hover:bg-success-50 transition-colors disabled:opacity-50">
                    {isValidating ? <span className="flex items-center gap-1"><Loader2 className="w-3 h-3 animate-spin" /> Validating…</span> : 'Validate ✓'}
                  </button>
                )}
              </div>
              <CodeBlock
                code={code || '# Policy will appear here after generation'}
                language="rego"
                fileName="policy.rego"
                maxHeight="420px"
              />
            </div>
          )}
        </div>
      )}

      {/* ── Validation result ──────────────────────────────────────────── */}
      {validationResult && (
        <div className="space-y-4">
          {/* Result banner */}
          <div className={`${card} border-2 ${validationResult.valid ? 'border-success-300 bg-success-50' : 'border-danger-300 bg-danger-50'}`}>
            <div className="flex items-start gap-3">
              {validationResult.valid
                ? <Check className="w-5 h-5 text-success-600 mt-0.5 flex-shrink-0" />
                : <AlertCircle className="w-5 h-5 text-danger-600 mt-0.5 flex-shrink-0" />}
              <div className="flex-1">
                <h3 className={`font-semibold mb-1 ${validationResult.valid ? 'text-success-700' : 'text-danger-700'}`}>
                  {validationResult.valid ? 'Validation Passed' : 'Validation Failed'}
                </h3>
                <p className="text-sm text-gray-700">{validationResult.message}</p>
              </div>
            </div>
          </div>

          {validationResult.valid && (
            <div className={card + ' space-y-4'}>
              <h3 className="text-lg font-semibold text-gray-900">What would you like to do?</h3>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {/* Enable for user */}
                <button
                  onClick={() => setEnabledForUser(true)}
                  className={`p-4 rounded-lg border-2 transition-all text-left ${enabledForUser ? 'border-success-400 bg-success-50' : 'border-gray-200 hover:border-success-300'}`}
                >
                  <div className="flex items-center justify-between mb-2">
                    <h4 className="font-semibold text-gray-900">Enable for Myself</h4>
                    {enabledForUser && <Check className="w-4 h-4 text-success-600" />}
                  </div>
                  <p className="text-xs text-gray-500">Make this policy always enabled for your account</p>
                </button>

                {/* Request org adoption */}
                <button
                  onClick={requestOrganisationalAdoption}
                  disabled={requestedOrg}
                  className={`p-4 rounded-lg border-2 transition-all text-left ${requestedOrg ? 'border-primary-300 bg-primary-50' : 'border-gray-200 hover:border-primary-300'}`}
                >
                  <div className="flex items-center justify-between mb-2">
                    <h4 className="font-semibold text-gray-900">Request Organisation Adoption</h4>
                    {orgStatus && (
                      <span className={`text-xs font-medium px-2 py-1 rounded-full ${
                        orgStatus === 'approved' ? 'bg-success-100 text-success-700'
                        : orgStatus === 'rejected' ? 'bg-danger-100 text-danger-700'
                        : 'bg-primary-100 text-primary-700'}`}>
                        {orgStatus === 'pending' ? 'Pending Admin Review' : orgStatus.charAt(0).toUpperCase() + orgStatus.slice(1)}
                      </span>
                    )}
                  </div>
                  <p className="text-xs text-gray-500">Request your organisation admin to approve this policy for everyone</p>
                  {orgStatus === 'pending' && (
                    <p className="mt-2 text-xs text-primary-600 flex items-center gap-1.5">
                      <Send className="w-3 h-3 animate-pulse" /> Request sent — awaiting admin review
                    </p>
                  )}
                </button>
              </div>

              <div className="border-t border-gray-100 pt-4 flex gap-3">
                <button
                  onClick={resetFlow}
                  className="flex-1 px-4 py-2 rounded-lg text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors"
                >
                  Create Another Policy
                </button>
                <button
                  onClick={() => navigate('/policies')}
                  className={`flex-1 ${btnPrimary} rounded-lg`}
                >
                  Save &amp; Return to Policies
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

export default PolicyGenerationPage;
