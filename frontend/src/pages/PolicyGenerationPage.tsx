import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Loader2, FileCode, Plus, X, Check, AlertCircle, Send, Building2 } from 'lucide-react';
import { CodeBlock } from '../components/shared/CodeBlock';
import {
  generatePolicy,
  validatePolicy as apiValidatePolicy,
  createPolicy,
  requestAdoption,
  isAdmin,
} from '../api/policyApi';

// ── Types ────────────────────────────────────────────────────────────────────

type PolicyType = 'iam' | 'resource_tags' | 'encryption' | 'network' | 'compliance' | 'custom';
type Provider   = 'aws' | 'azure' | 'gcp';

const POLICY_TYPES: { value: PolicyType; label: string }[] = [
  { value: 'iam',           label: 'IAM Policies'      },
  { value: 'resource_tags', label: 'Resource Tags'     },
  { value: 'encryption',    label: 'Encryption Policy' },
  { value: 'network',       label: 'Network Policy'    },
  { value: 'compliance',    label: 'Compliance Policy' },
  { value: 'custom',        label: 'Custom Policy'     },
];

const PROVIDERS: { value: Provider; label: string }[] = [
  { value: 'aws',   label: 'AWS'   },
  { value: 'azure', label: 'Azure' },
  { value: 'gcp',   label: 'GCP'   },
];


// ── Shared styles ─────────────────────────────────────────────────────────────

const card      = 'bg-white rounded-xl border border-gray-200 shadow-sm p-6';
const inp       = 'w-full px-3 py-2 text-sm border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-primary-400 focus:border-transparent placeholder-gray-400';
const btnPrimary = 'inline-flex items-center justify-center gap-2 px-6 py-3 rounded-full text-sm font-semibold text-white bg-gradient-to-r from-primary-600 to-primary-500 shadow-md hover:brightness-110 active:scale-95 transition-all disabled:opacity-50';

// ── Page ─────────────────────────────────────────────────────────────────────

const PolicyGenerationPage: React.FC = () => {
  const navigate = useNavigate();

  const [policyType,    setPolicyType]    = useState<PolicyType>('iam');
  const [provider,      setProvider]      = useState<Provider>('aws');
  const [policyName,    setPolicyName]    = useState('');
  const [description,   setDescription]  = useState('');
  const [principalType, setPrincipalType] = useState<'user' | 'role' | 'service'>('user');
  const [effect,        setEffect]        = useState<'allow' | 'deny'>('allow');
  const [conditions,    setConditions]    = useState<{ key: string; value: string }[]>([]);

  const [code,             setCode]             = useState('');
  const [isGenerating,     setIsGenerating]     = useState(false);
  const [generateError,    setGenerateError]    = useState<string | null>(null);
  const [generatedMode,    setGeneratedMode]    = useState<'llm' | 'custom' | null>(null);
  const [customCode,       setCustomCode]       = useState('');
  const [isValidating,     setIsValidating]     = useState(false);
  const [validationResult, setValidationResult] = useState<{ valid: boolean; message: string; warnings?: string[] } | null>(null);
  const [isSaving,         setIsSaving]         = useState(false);
  const [saveError,        setSaveError]        = useState<string | null>(null);
  const [savedPolicyId,    setSavedPolicyId]    = useState<string | null>(null);
  const [adoptionStatus,   setAdoptionStatus]   = useState<'idle' | 'requesting' | 'done'>('idle');
  const [adoptionError,    setAdoptionError]    = useState<string | null>(null);
  const [orgPolicyMode,    setOrgPolicyMode]    = useState<'optional' | 'mandatory'>('optional');

  const userIsAdmin = isAdmin();

  const activeCode = generatedMode === 'custom' ? customCode : code;

  const handleGenerate = async () => {
    if (!description.trim() || description.trim().length < 20) {
      setGenerateError('Description must be at least 20 characters to generate a policy.');
      return;
    }
    setIsGenerating(true);
    setGenerateError(null);
    try {
      const result = await generatePolicy({
        description: description.trim(),
        provider,
        name: policyName.trim() || undefined,
      });
      setCode(result.rego_code);
    } catch (err) {
      setGenerateError(err instanceof Error ? err.message : 'Policy generation failed');
    } finally {
      setIsGenerating(false);
    }
  };

  const handleGenerateWithLLM = () => { setGeneratedMode('llm'); };
  const handleCustomPolicy    = () => { setGeneratedMode('custom'); };

  const handleValidate = async () => {
    const codeToValidate = generatedMode === 'custom' ? customCode : code;
    if (!codeToValidate.trim()) return;
    setIsValidating(true);
    try {
      const result = await apiValidatePolicy(codeToValidate);
      const errorMsg  = result.errors.join('; ');
      const warnMsg   = result.warnings.join('; ');
      setValidationResult({
        valid: result.valid,
        message: result.valid
          ? (result.warnings.length
              ? `Policy is valid with warnings: ${warnMsg}`
              : 'Policy validation passed. All syntax and security checks completed successfully.')
          : `Validation failed: ${errorMsg}`,
        warnings: result.warnings,
      });
    } catch (err) {
      setValidationResult({
        valid: false,
        message: err instanceof Error ? err.message : 'Validation request failed',
      });
    } finally {
      setIsValidating(false);
    }
  };

  const handleSave = async (adoptForOrg = false): Promise<string | null> => {
    const codeToSave = generatedMode === 'custom' ? customCode : code;
    if (!codeToSave.trim()) return null;
    setIsSaving(true);
    setSaveError(null);
    try {
      const orgTagSuffix = adoptForOrg && userIsAdmin
        ? (orgPolicyMode === 'mandatory'
          ? ',mandatory:true,canDisable:false'
          : ',mandatory:false,canDisable:true')
        : '';
      const saved = await createPolicy({
        name:        policyName.trim() || `policy-${Date.now()}`,
        description: description.trim() || 'No description provided',
        provider,
        rego_code:   codeToSave,
        tags:        `type:${policyType},profile:ALL${orgTagSuffix}`,
        is_admin:    adoptForOrg && userIsAdmin,
      });
      setSavedPolicyId(saved.id);
      return saved.id;
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : 'Failed to save policy');
      return null;
    } finally {
      setIsSaving(false);
    }
  };

  const handleSavePersonal = async () => {
    const id = await handleSave(false);
    if (id) navigate('/policies');
  };

  const handleSaveAndAdoptOrg = async () => {
    const id = await handleSave(true);
    if (id) navigate('/policies');
  };

  const handleSaveAndRequestAdoption = async () => {
    setAdoptionStatus('requesting');
    setAdoptionError(null);
    const id = savedPolicyId ?? await handleSave(false);
    if (!id) { setAdoptionStatus('idle'); return; }
    try {
      await requestAdoption(id);
      setAdoptionStatus('done');
    } catch (err) {
      setAdoptionError(err instanceof Error ? err.message : 'Request failed');
      setAdoptionStatus('idle');
    }
  };

  const resetFlow = () => {
    setGeneratedMode(null); setCustomCode(''); setCode('');
    setValidationResult(null); setSavedPolicyId(null);
    setAdoptionStatus('idle'); setAdoptionError(null);
    setGenerateError(null); setSaveError(null);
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
            onClick={() => navigate('/policies')}
            className="border border-gray-300 text-gray-600 px-4 py-2 rounded-lg text-sm font-medium hover:bg-gray-50 transition-colors"
          >
            ← Back to Policies
          </button>
        </div>
      </div>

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
                onClick={() => { setGeneratedMode(null); setCustomCode(''); setValidationResult(null); setCode(''); setGenerateError(null); }}
                className="text-xs text-gray-400 hover:text-gray-700"
              >
                Change mode
              </button>
            </div>

            {/* LLM form */}
            {generatedMode === 'llm' && (
              <div className="space-y-4">

                {/* Provider */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Cloud Provider</label>
                  <div className="flex gap-2">
                    {PROVIDERS.map((p) => (
                      <button
                        key={p.value}
                        onClick={() => setProvider(p.value)}
                        className={`flex-1 p-2.5 rounded-lg text-xs font-medium border transition-colors
                          ${provider === p.value
                            ? 'border-primary-400 bg-primary-50 text-primary-700'
                            : 'border-gray-200 text-gray-500 hover:border-gray-400'}`}
                      >
                        {p.label}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Policy type */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Policy Type</label>
                  <div className="grid grid-cols-2 gap-2">
                    {POLICY_TYPES.map((pt) => (
                      <button
                        key={pt.value}
                        onClick={() => setPolicyType(pt.value)}
                        className={`p-2.5 rounded-lg text-xs font-medium border transition-colors
                          ${policyType === pt.value
                            ? 'border-primary-400 bg-primary-50 text-primary-700'
                            : 'border-gray-200 text-gray-500 hover:border-gray-400'}`}
                      >
                        {pt.label}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Name */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Policy Name</label>
                  <input
                    className={inp}
                    value={policyName}
                    onChange={(e) => setPolicyName(e.target.value)}
                    placeholder="e.g., S3ReadOnlyAccess"
                  />
                </div>

                {/* Description */}
                <div>
                  <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">
                    Description <span className="text-gray-400 font-normal normal-case">(min 20 chars)</span>
                  </label>
                  <textarea
                    className={`${inp} h-20 resize-none`}
                    value={description}
                    onChange={(e) => setDescription(e.target.value)}
                    placeholder="Describe the purpose and requirements of this policy..."
                  />
                  {description.length > 0 && description.length < 20 && (
                    <p className="text-xs text-warning-600 mt-1">{20 - description.length} more characters needed</p>
                  )}
                </div>

                {/* IAM-specific fields */}
                {policyType === 'iam' && (
                  <>
                    <div>
                      <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Principal Type</label>
                      <select className={inp} value={principalType} onChange={(e) => setPrincipalType(e.target.value as typeof principalType)}>
                        <option value="user">User</option>
                        <option value="role">Role</option>
                        <option value="service">Service</option>
                      </select>
                    </div>

                    <div>
                      <label className="text-xs font-semibold text-gray-900 uppercase tracking-wider block mb-1.5">Effect</label>
                      <div className="flex gap-2">
                        {(['allow', 'deny'] as const).map((e) => (
                          <button
                            key={e}
                            onClick={() => setEffect(e)}
                            className={`flex-1 p-2.5 rounded-lg text-sm font-medium border transition-colors capitalize
                              ${effect === e
                                ? e === 'allow'
                                  ? 'border-success-400 bg-success-50 text-success-700'
                                  : 'border-danger-400 bg-danger-50 text-danger-700'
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
                        <button
                          onClick={() => setConditions((c) => [...c, { key: '', value: '' }])}
                          className="text-primary-600 text-xs flex items-center gap-1 hover:underline"
                        >
                          <Plus className="w-3 h-3" /> Add
                        </button>
                      </div>
                      {conditions.map((c, i) => (
                        <div key={i} className="flex gap-2 mb-2">
                          <input
                            className={`${inp} flex-1`}
                            placeholder="Key"
                            value={c.key}
                            onChange={(e) => { const n = [...conditions]; n[i].key = e.target.value; setConditions(n); }}
                          />
                          <input
                            className={`${inp} flex-1`}
                            placeholder="Value"
                            value={c.value}
                            onChange={(e) => { const n = [...conditions]; n[i].value = e.target.value; setConditions(n); }}
                          />
                          <button onClick={() => setConditions(conditions.filter((_, j) => j !== i))} className="p-2 hover:bg-gray-100 rounded-lg">
                            <X className="w-4 h-4 text-gray-400" />
                          </button>
                        </div>
                      ))}
                    </div>
                  </>
                )}

                {generateError && (
                  <div className="flex items-start gap-2 text-xs text-danger-700 bg-danger-50 border border-danger-200 rounded-lg p-3">
                    <AlertCircle className="w-3.5 h-3.5 flex-shrink-0 mt-0.5" />
                    <span>{generateError}</span>
                  </div>
                )}

                <button onClick={handleGenerate} disabled={isGenerating} className={`w-full ${btnPrimary}`}>
                  {isGenerating
                    ? <><Loader2 className="w-4 h-4 animate-spin" /> Generating…</>
                    : <><FileCode className="w-4 h-4" /> Generate Policy</>}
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
                  onChange={(e) => setCustomCode(e.target.value)}
                  placeholder={'# Write your Rego policy here...\npackage my_policy\n\nimport future.keywords.if\n\ndefault allow := false'}
                />
                <button
                  onClick={handleValidate}
                  disabled={!customCode.trim() || isValidating}
                  className={`w-full ${btnPrimary}`}
                >
                  {isValidating
                    ? <><Loader2 className="w-4 h-4 animate-spin" /> Validating…</>
                    : 'Validate Policy'}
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
                  <button
                    onClick={handleValidate}
                    disabled={isValidating}
                    className="text-xs font-medium px-3 py-1.5 rounded-lg border border-success-300 text-success-700 hover:bg-success-50 transition-colors disabled:opacity-50"
                  >
                    {isValidating
                      ? <span className="flex items-center gap-1"><Loader2 className="w-3 h-3 animate-spin" /> Validating…</span>
                      : 'Validate ✓'}
                  </button>
                )}
              </div>
              <CodeBlock
                code={activeCode || '# Policy will appear here after generation'}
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
              {!validationResult.valid && (
                <button
                  onClick={() => setValidationResult(null)}
                  className="text-xs text-gray-500 hover:text-gray-700 underline"
                >
                  Edit
                </button>
              )}
            </div>
          </div>

          {validationResult.valid && (
            <div className={card + ' space-y-4'}>
              <h3 className="text-lg font-semibold text-gray-900">Save policy</h3>

              {/* Adoption-done banner */}
              {adoptionStatus === 'done' && (
                <div className="flex items-center gap-2 p-3 bg-primary-50 border border-primary-200 rounded-lg text-sm text-primary-700">
                  <Send className="w-4 h-4 flex-shrink-0" />
                  <span>Adoption request sent — the org admin will be notified.</span>
                </div>
              )}

              {/* Error banners */}
              {(saveError || adoptionError) && (
                <div className="flex items-center gap-2 text-xs text-danger-700 bg-danger-50 border border-danger-200 rounded-lg p-3">
                  <AlertCircle className="w-3.5 h-3.5 flex-shrink-0" />
                  <span>{saveError || adoptionError}</span>
                </div>
              )}

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {userIsAdmin && (
                  <div className="md:col-span-2">
                    <p className="text-xs font-semibold text-gray-500 mb-2">Org policy enforcement</p>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                      <button
                        onClick={() => setOrgPolicyMode('optional')}
                        className={`p-3 rounded-lg border text-left transition-all ${orgPolicyMode === 'optional'
                          ? 'border-primary-300 bg-primary-50'
                          : 'border-gray-200 hover:border-primary-300'}`}
                      >
                        <p className="text-sm font-semibold text-gray-900">Optional</p>
                        <p className="text-xs text-gray-500">Members can disable it in their pipeline.</p>
                      </button>
                      <button
                        onClick={() => setOrgPolicyMode('mandatory')}
                        className={`p-3 rounded-lg border text-left transition-all ${orgPolicyMode === 'mandatory'
                          ? 'border-primary-300 bg-primary-50'
                          : 'border-gray-200 hover:border-primary-300'}`}
                      >
                        <p className="text-sm font-semibold text-gray-900">Mandatory</p>
                        <p className="text-xs text-gray-500">Always enforced for all pipelines.</p>
                      </button>
                    </div>
                  </div>
                )}
                {/* Save as personal */}
                <button
                  onClick={handleSavePersonal}
                  disabled={isSaving || adoptionStatus === 'done'}
                  className="p-4 rounded-lg border-2 border-gray-200 hover:border-success-300 transition-all text-left disabled:opacity-50"
                >
                  <div className="flex items-center gap-2 mb-2">
                    <Check className="w-4 h-4 text-success-600" />
                    <h4 className="font-semibold text-gray-900">Save as Personal Policy</h4>
                  </div>
                  <p className="text-xs text-gray-500">Keep this policy in your own library — only you can see and use it.</p>
                </button>

                {/* Admin: adopt immediately / Member: request adoption */}
                {userIsAdmin ? (
                  <button
                    onClick={handleSaveAndAdoptOrg}
                    disabled={isSaving || adoptionStatus === 'done'}
                    className="p-4 rounded-lg border-2 border-primary-200 hover:border-primary-400 bg-primary-50 transition-all text-left disabled:opacity-50"
                  >
                    <div className="flex items-center gap-2 mb-2">
                      <Building2 className="w-4 h-4 text-primary-600" />
                      <h4 className="font-semibold text-gray-900">Save & Adopt for Org</h4>
                    </div>
                    <p className="text-xs text-gray-500">Immediately publish this policy org-wide — all members will see it.</p>
                  </button>
                ) : (
                  <button
                    onClick={handleSaveAndRequestAdoption}
                    disabled={isSaving || adoptionStatus !== 'idle'}
                    className={`p-4 rounded-lg border-2 transition-all text-left disabled:opacity-50
                      ${adoptionStatus === 'done'
                        ? 'border-primary-300 bg-primary-50'
                        : 'border-gray-200 hover:border-primary-300'}`}
                  >
                    <div className="flex items-center gap-2 mb-2">
                      {adoptionStatus === 'requesting'
                        ? <Loader2 className="w-4 h-4 animate-spin text-primary-500" />
                        : <Send className="w-4 h-4 text-primary-500" />}
                      <h4 className="font-semibold text-gray-900">Save & Request Org Adoption</h4>
                    </div>
                    <p className="text-xs text-gray-500">
                      {adoptionStatus === 'done'
                        ? 'Request sent — awaiting admin review.'
                        : 'Submit to your org admin for approval. You\'ll be notified of the decision.'}
                    </p>
                  </button>
                )}
              </div>

              <div className="border-t border-gray-100 pt-4">
                <button
                  onClick={resetFlow}
                  className="px-4 py-2 rounded-lg text-sm font-medium text-gray-500 hover:bg-gray-100 transition-colors"
                >
                  ← Create Another Policy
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
