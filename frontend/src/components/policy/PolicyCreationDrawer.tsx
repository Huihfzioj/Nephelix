import React, { useState } from 'react';
import {
  X, FileCode, Loader2, Check, AlertCircle, Plus, Trash2,
  Shield, Network, Lock, Settings, Send,
} from 'lucide-react';

// ── Types ────────────────────────────────────────────────────────────────────
type GenMode = 'llm' | 'custom' | null;
type PolicyTypeKey = 'compliance' | 'network' | 'encryption' | 'custom';

const POLICY_TYPES: { value: PolicyTypeKey; label: string; icon: React.ReactNode }[] = [
  { value: 'compliance', label: 'Compliance', icon: <Shield className="w-4 h-4" /> },
  { value: 'network',    label: 'Network',    icon: <Network className="w-4 h-4" /> },
  { value: 'encryption', label: 'Encryption', icon: <Lock className="w-4 h-4" /> },
  { value: 'custom',     label: 'Custom',     icon: <Settings className="w-4 h-4" /> },
];

const TEMPLATES = [
  { id: 't1', name: 'Read-Only S3 Access', category: 'common',   code: 'package s3\ndefault allow = false\nallow { input.action == "s3:GetObject" }' },
  { id: 't2', name: 'Enforce Encryption',  category: 'security', code: 'package encryption\ndefault deny = false\ndeny { not input.encryption_enabled }' },
  { id: 't3', name: 'Cost Tags Required',  category: 'cost',     code: 'package tags\ndefault deny = false\ndeny { not input.tags["CostCenter"] }' },
  { id: 't4', name: 'Network Isolation',   category: 'security', code: 'package network\ndefault deny = false\ndeny { input.public_access }' },
];

const MOCK_GENERATED = `package generated_policy

default allow = false

allow {
  input.region == "eu-west-1"
  input.encryption_enabled
  input.tags["CostCenter"]
}`;

// ── Props ────────────────────────────────────────────────────────────────────
export interface NewPolicy {
  name: string;
  description: string;
  type: PolicyTypeKey;
  regoCode: string;
}

interface Props {
  open: boolean;
  onClose: () => void;
  onSave: (policy: NewPolicy) => void;
}

// ── Component ────────────────────────────────────────────────────────────────
const PolicyCreationDrawer: React.FC<Props> = ({ open, onClose, onSave }) => {
  const [mode, setMode]                       = useState<GenMode>(null);
  const [showTemplates, setShowTemplates]     = useState(false);
  const [policyType, setPolicyType]           = useState<PolicyTypeKey>('compliance');
  const [policyName, setPolicyName]           = useState('');
  const [description, setDescription]         = useState('');
  const [conditions, setConditions]           = useState<{ key: string; value: string }[]>([]);
  const [customCode, setCustomCode]           = useState('');
  const [code, setCode]                       = useState('');
  const [isGenerating, setIsGenerating]       = useState(false);
  const [isValidating, setIsValidating]       = useState(false);
  const [validationResult, setValidationResult] = useState<{ valid: boolean; message: string } | null>(null);
  const [enabledForUser, setEnabledForUser]   = useState(false);
  const [orgStatus, setOrgStatus]             = useState<'pending' | 'approved' | 'rejected' | null>(null);

  const reset = () => {
    setMode(null); setShowTemplates(false); setPolicyType('compliance');
    setPolicyName(''); setDescription(''); setConditions([]);
    setCustomCode(''); setCode(''); setIsGenerating(false); setIsValidating(false);
    setValidationResult(null); setEnabledForUser(false); setOrgStatus(null);
  };

  const handleClose = () => { reset(); onClose(); };

  const handleGenerate = () => {
    setIsGenerating(true);
    setTimeout(() => { setCode(MOCK_GENERATED); setIsGenerating(false); }, 1500);
  };

  const handleValidate = (src: string) => {
    setCode(src);
    setIsValidating(true);
    setTimeout(() => {
      setValidationResult({ valid: true, message: 'All syntax and security checks passed.' });
      setIsValidating(false);
    }, 1500);
  };

  const handleRequestOrg = () => {
    setOrgStatus('pending');
    setTimeout(() => setOrgStatus(Math.random() > 0.3 ? 'approved' : 'rejected'), 3000);
  };

  const handleSave = () => {
    onSave({ name: policyName || 'New Policy', description, type: policyType, regoCode: code });
    handleClose();
  };

  // ── Shared input style ───────────────────────────────────────────────────
  const inp = 'w-full px-3 py-2 text-sm border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-primary-400 focus:border-transparent placeholder-gray-400';

  if (!open) return null;

  return (
    <>
      {/* Backdrop */}
      <div className="fixed inset-0 bg-black/30 z-40 backdrop-blur-sm" onClick={handleClose} />

      {/* Drawer */}
      <aside className="fixed right-0 top-0 h-screen w-full max-w-2xl bg-white shadow-2xl z-50 flex flex-col overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100">
          <div>
            <h2 className="text-lg font-bold text-gray-900">Create Policy</h2>
            <p className="text-xs text-gray-400 mt-0.5">Generate or write a new security policy</p>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={() => setShowTemplates(s => !s)}
              className="text-xs font-medium px-3 py-1.5 rounded-lg border border-gray-200 text-gray-500 hover:bg-gray-50 transition-colors"
            >
              {showTemplates ? 'Hide Templates' : 'View Templates'}
            </button>
            <button onClick={handleClose} className="p-2 rounded-lg hover:bg-gray-100 transition-colors">
              <X className="w-4 h-4 text-gray-500" />
            </button>
          </div>
        </div>

        {/* Scrollable body */}
        <div className="flex-1 overflow-y-auto p-6 space-y-6">

          {/* Templates grid */}
          {showTemplates && (
            <div className="grid grid-cols-2 gap-3">
              {TEMPLATES.map(t => (
                <button
                  key={t.id}
                  onClick={() => { setCode(t.code); setCustomCode(t.code); setShowTemplates(false); if (!mode) setMode('custom'); }}
                  className="text-left p-3 rounded-xl border border-gray-200 hover:border-primary-300 hover:bg-primary-50/40 transition-all"
                >
                  <p className="text-sm font-semibold text-gray-900">{t.name}</p>
                  <span className="text-xs text-gray-400 capitalize">{t.category}</span>
                </button>
              ))}
            </div>
          )}

          {/* Mode selection */}
          {!mode && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <button
                onClick={() => { setMode('llm'); handleGenerate(); }}
                className="p-5 rounded-xl border-2 border-primary-100 hover:border-primary-400 bg-primary-50/30 hover:bg-primary-50 transition-all text-left"
              >
                <div className="flex items-center gap-3 mb-2">
                  <div className="w-10 h-10 rounded-lg bg-primary-100 flex items-center justify-center">
                    <FileCode className="w-5 h-5 text-primary-600" />
                  </div>
                  <h3 className="font-semibold text-gray-900">LLM-Generated</h3>
                </div>
                <p className="text-xs text-gray-500">AI generates a policy from your config and best practices</p>
                <span className="mt-3 inline-block px-2.5 py-0.5 rounded-full bg-primary-100 text-primary-600 text-xs font-semibold">Recommended</span>
              </button>

              <button
                onClick={() => setMode('custom')}
                className="p-5 rounded-xl border-2 border-gray-200 hover:border-gray-400 transition-all text-left"
              >
                <div className="flex items-center gap-3 mb-2">
                  <div className="w-10 h-10 rounded-lg bg-gray-100 flex items-center justify-center">
                    <FileCode className="w-5 h-5 text-gray-600" />
                  </div>
                  <h3 className="font-semibold text-gray-900">Write Custom</h3>
                </div>
                <p className="text-xs text-gray-500">Full control — write your own Rego or JSON policy</p>
                <span className="mt-3 inline-block px-2.5 py-0.5 rounded-full bg-gray-100 text-gray-500 text-xs font-semibold">Advanced</span>
              </button>
            </div>
          )}

          {/* LLM config form */}
          {mode === 'llm' && !validationResult && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              {/* Left: form */}
              <div className="space-y-4">
                <div className="flex items-center justify-between">
                  <h3 className="text-sm font-bold text-gray-900 uppercase tracking-wider">Configuration</h3>
                  <button onClick={() => { setMode(null); setCode(''); }} className="text-xs text-gray-400 hover:text-gray-700">Change mode</button>
                </div>

                {/* Type */}
                <div>
                  <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider block mb-2">Policy Type</label>
                  <div className="grid grid-cols-2 gap-2">
                    {POLICY_TYPES.map(pt => (
                      <button
                        key={pt.value}
                        onClick={() => setPolicyType(pt.value)}
                        className={`flex items-center gap-2 p-2.5 rounded-lg text-xs font-medium border transition-colors ${policyType === pt.value ? 'border-primary-400 bg-primary-50 text-primary-700' : 'border-gray-200 text-gray-500 hover:border-gray-300'}`}
                      >
                        {pt.icon} {pt.label}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Name */}
                <div>
                  <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider block mb-1.5">Policy Name</label>
                  <input className={inp} value={policyName} onChange={e => setPolicyName(e.target.value)} placeholder="e.g. S3ReadOnlyAccess" />
                </div>

                {/* Description */}
                <div>
                  <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider block mb-1.5">Description</label>
                  <textarea className={`${inp} h-20 resize-none`} value={description} onChange={e => setDescription(e.target.value)} placeholder="Describe the purpose…" />
                </div>

                {/* Conditions */}
                <div>
                  <div className="flex items-center justify-between mb-1.5">
                    <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider">Conditions</label>
                    <button onClick={() => setConditions(c => [...c, { key: '', value: '' }])} className="text-xs text-primary-600 flex items-center gap-1 hover:underline">
                      <Plus className="w-3 h-3" /> Add
                    </button>
                  </div>
                  {conditions.map((c, i) => (
                    <div key={i} className="flex gap-2 mb-2">
                      <input className={`${inp} flex-1`} placeholder="Key" value={c.key} onChange={e => { const n = [...conditions]; n[i].key = e.target.value; setConditions(n); }} />
                      <input className={`${inp} flex-1`} placeholder="Value" value={c.value} onChange={e => { const n = [...conditions]; n[i].value = e.target.value; setConditions(n); }} />
                      <button onClick={() => setConditions(conditions.filter((_, j) => j !== i))} className="p-2 rounded-lg hover:bg-gray-100">
                        <Trash2 className="w-4 h-4 text-gray-400" />
                      </button>
                    </div>
                  ))}
                </div>

                <button
                  onClick={handleGenerate}
                  disabled={isGenerating}
                  className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-xl bg-primary-600 text-white text-sm font-semibold hover:bg-primary-700 disabled:opacity-50 transition-all"
                >
                  {isGenerating ? <><Loader2 className="w-4 h-4 animate-spin" /> Generating…</> : <><FileCode className="w-4 h-4" /> Generate Policy</>}
                </button>
              </div>

              {/* Right: preview */}
              {!isGenerating && code && (
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-sm font-bold text-gray-900 uppercase tracking-wider">Preview</h3>
                    <button
                      onClick={() => handleValidate(code)}
                      disabled={isValidating}
                      className="flex items-center gap-1.5 text-xs font-semibold px-3 py-1.5 rounded-lg bg-success-100 text-success-700 hover:bg-success-200 disabled:opacity-50 transition-colors"
                    >
                      {isValidating ? <><Loader2 className="w-3 h-3 animate-spin" /> Validating…</> : <><Check className="w-3 h-3" /> Validate</>}
                    </button>
                  </div>
                  <pre className="bg-gray-900 text-green-400 text-xs rounded-xl p-4 overflow-x-auto leading-relaxed font-mono whitespace-pre-wrap">{code}</pre>
                </div>
              )}
            </div>
          )}

          {/* Custom editor */}
          {mode === 'custom' && !validationResult && (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold text-gray-900 uppercase tracking-wider">Custom Policy Editor</h3>
                <button onClick={() => setMode(null)} className="text-xs text-gray-400 hover:text-gray-700">Change mode</button>
              </div>
              <div>
                <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider block mb-1.5">Policy Name</label>
                <input className={inp} value={policyName} onChange={e => setPolicyName(e.target.value)} placeholder="e.g. NoPublicRDS" />
              </div>
              <div>
                <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider block mb-1.5">Rego / JSON Code</label>
                <textarea
                  className={`${inp} h-64 font-mono resize-none`}
                  value={customCode}
                  onChange={e => setCustomCode(e.target.value)}
                  placeholder="Paste or write your policy here…"
                />
              </div>
              <button
                onClick={() => handleValidate(customCode)}
                disabled={!customCode.trim() || isValidating}
                className="w-full flex items-center justify-center gap-2 px-4 py-2.5 rounded-xl bg-primary-600 text-white text-sm font-semibold hover:bg-primary-700 disabled:opacity-50 transition-all"
              >
                {isValidating ? <><Loader2 className="w-4 h-4 animate-spin" /> Validating…</> : 'Validate Policy'}
              </button>
            </div>
          )}

          {/* Validation result */}
          {validationResult && (
            <div className="space-y-5">
              <div className={`rounded-xl p-5 border-2 flex items-start gap-3 ${validationResult.valid ? 'border-success-200 bg-success-50' : 'border-danger-200 bg-danger-50'}`}>
                {validationResult.valid
                  ? <Check className="w-5 h-5 text-success-600 mt-0.5 flex-shrink-0" />
                  : <AlertCircle className="w-5 h-5 text-danger-600 mt-0.5 flex-shrink-0" />}
                <div>
                  <p className={`font-semibold text-sm ${validationResult.valid ? 'text-success-700' : 'text-danger-700'}`}>
                    {validationResult.valid ? 'Validation Passed' : 'Validation Failed'}
                  </p>
                  <p className="text-xs text-gray-600 mt-0.5">{validationResult.message}</p>
                </div>
              </div>

              {/* Preview code */}
              <pre className="bg-gray-900 text-green-400 text-xs rounded-xl p-4 overflow-x-auto leading-relaxed font-mono whitespace-pre-wrap">{code}</pre>

              {validationResult.valid && (
                <div className="space-y-4">
                  <h3 className="font-semibold text-gray-900">What would you like to do?</h3>
                  <div className="grid grid-cols-2 gap-4">
                    <button
                      onClick={() => setEnabledForUser(true)}
                      className={`p-4 rounded-xl border-2 text-left transition-all ${enabledForUser ? 'border-success-400 bg-success-50' : 'border-gray-200 hover:border-success-300'}`}
                    >
                      <div className="flex items-center justify-between mb-1">
                        <p className="text-sm font-semibold text-gray-900">Enable for Myself</p>
                        {enabledForUser && <Check className="w-4 h-4 text-success-600" />}
                      </div>
                      <p className="text-xs text-gray-500">Make this policy always active for your account</p>
                    </button>

                    <button
                      onClick={handleRequestOrg}
                      disabled={!!orgStatus}
                      className={`p-4 rounded-xl border-2 text-left transition-all ${orgStatus ? 'border-primary-300 bg-primary-50' : 'border-gray-200 hover:border-primary-300'}`}
                    >
                      <div className="flex items-center justify-between mb-1">
                        <p className="text-sm font-semibold text-gray-900">Request Org Adoption</p>
                        {orgStatus && (
                          <span className={`text-xs font-medium px-2 py-0.5 rounded-full ${orgStatus === 'approved' ? 'bg-success-100 text-success-700' : orgStatus === 'rejected' ? 'bg-danger-100 text-danger-700' : 'bg-primary-100 text-primary-700'}`}>
                            {orgStatus === 'pending' ? 'Pending…' : orgStatus}
                          </span>
                        )}
                      </div>
                      <p className="text-xs text-gray-500">Request admin approval for organisation-wide rollout</p>
                      {orgStatus === 'pending' && (
                        <div className="mt-2 flex items-center gap-1.5 text-xs text-primary-600">
                          <Send className="w-3 h-3 animate-pulse" /> Request sent — awaiting admin review
                        </div>
                      )}
                    </button>
                  </div>

                  <div className="flex gap-3 pt-2 border-t border-gray-100">
                    <button
                      onClick={reset}
                      className="flex-1 px-4 py-2 rounded-xl text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors"
                    >
                      Create Another
                    </button>
                    <button
                      onClick={handleSave}
                      className="flex-1 px-4 py-2 rounded-xl text-sm font-semibold bg-primary-600 text-white hover:bg-primary-700 transition-colors"
                    >
                      Save Policy
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      </aside>
    </>
  );
};

export default PolicyCreationDrawer;
