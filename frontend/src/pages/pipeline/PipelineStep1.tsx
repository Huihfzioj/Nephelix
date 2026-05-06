import React, { useState, useEffect } from 'react';
import { mockPipelineConfig } from '@/data/mockData';
import { useNavigate } from 'react-router-dom';
import { Shield, Lock, User, ChevronRight, Globe, Building2 } from 'lucide-react';
import type { SecurityProfile } from '@/types/pipeline-ui';

const profiles: { id: SecurityProfile; label: string; desc: string }[] = [
  { id: 'STRICT',   label: 'Strict',   desc: 'Maximum security, all policies enforced' },
  { id: 'STANDARD', label: 'Standard', desc: 'Balanced security and flexibility' },
  { id: 'MINIMAL',  label: 'Minimal',  desc: 'Essential security only' },
];

const PipelineStep1: React.FC = () => {
  const navigate = useNavigate();
  const config = mockPipelineConfig;
  const [repoUrl, setRepoUrl] = useState(config.repositoryUrl);
  const [cloudPref, setCloudPref] = useState<'aws' | 'gcp' | 'azure'>(config.cloudPreference);
  const [profile, setProfile] = useState<SecurityProfile>(config.selectedProfile);
  const [optionalPolicies, setOptionalPolicies] = useState(config.organization.optionalPolicies);
  const [userPolicies, setUserPolicies] = useState(config.userSpecificPolicies);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  const toggleOptional = (id: string) =>
    setOptionalPolicies(prev => prev.map(p => p.id === id ? { ...p, enabled: !p.enabled } : p));
  const toggleUser = (id: string) =>
    setUserPolicies(prev => prev.map(p => p.id === id ? { ...p, enabled: !p.enabled } : p));

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Start New Pipeline</h1>
        <p className="text-sm text-muted-foreground mt-1">Configure repository and policy settings</p>
      </div>

      {/* Repo URL */}
      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Globe className="w-5 h-5 text-accent" /> Repository
        </h2>
        <div className="space-y-4">
          <div>
            <label className="text-sm font-medium text-foreground block mb-1.5">GitHub Repository URL</label>
            <input
              value={repoUrl}
              onChange={e => setRepoUrl(e.target.value)}
              placeholder="https://github.com/org/repo"
              className="nephele-input w-full"
            />
          </div>
          <div>
            <label className="text-sm font-medium text-foreground block mb-1.5">Cloud Provider</label>
            <div className="flex gap-2 flex-wrap">
              <button
                onClick={() => setCloudPref('aws')}
                className={`px-4 py-2 rounded-lg text-sm font-medium transition-all ${cloudPref === 'aws' ? 'nephele-gradient-cta text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'}`}
              >
                Automatic
              </button>
              {(['aws', 'gcp', 'azure'] as const).map(cp => (
                <button
                  key={cp}
                  onClick={() => setCloudPref(cp)}
                  className={`px-4 py-2 rounded-lg text-sm font-medium transition-all ${cloudPref === cp ? 'nephele-gradient-cta text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'}`}
                >
                  {cp === 'aws' ? 'AWS' : cp === 'gcp' ? 'Google Cloud' : 'Azure'}
                </button>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* Security Profile */}
      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Shield className="w-5 h-5 text-accent" /> Security Profile
        </h2>
        <div className="grid grid-cols-3 gap-3">
          {profiles.map(p => (
            <button
              key={p.id}
              onClick={() => setProfile(p.id)}
              className={`p-4 rounded-xl border-2 text-left transition-all ${profile === p.id ? 'border-accent bg-accent/5' : 'border-gray-200 hover:border-gray-400'}`}
            >
              <p className="font-semibold text-foreground">{p.label}</p>
              <p className="text-xs text-muted-foreground mt-1">{p.desc}</p>
            </button>
          ))}
        </div>
      </div>

      {/* Obligatory Policies */}
      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Lock className="w-5 h-5 text-destructive" /> Obligatory Policies
        </h2>
        <p className="text-xs text-muted-foreground mb-3 flex items-center gap-1">
          <Building2 className="w-3 h-3" /> Enabled by {config.organization.name} — cannot be disabled
        </p>
        <div className="space-y-2">
          {config.organization.obligatoryPolicies.map(p => (
            <div key={p.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50">
              <div>
                <p className="text-sm font-medium text-foreground">{p.name}</p>
                <p className="text-xs text-muted-foreground">{p.description}</p>
              </div>
              <div className="w-10 h-5 rounded-full bg-accent/30 flex items-center justify-end px-0.5 opacity-50 cursor-not-allowed">
                <div className="w-4 h-4 rounded-full bg-accent" />
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Optional Organization Policies */}
      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <Building2 className="w-5 h-5 text-blue-500" /> Organization Optional Policies
        </h2>
        <div className="space-y-2">
          {optionalPolicies.map(p => (
            <div key={p.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50/50">
              <div>
                <p className="text-sm font-medium text-foreground">{p.name}</p>
                <p className="text-xs text-muted-foreground">{p.description}</p>
              </div>
              <button
                onClick={() => toggleOptional(p.id)}
                className={`w-10 h-5 rounded-full flex items-center px-0.5 transition-all ${p.enabled ? 'bg-accent justify-end' : 'bg-gray-300 justify-start'}`}
              >
                <div className="w-4 h-4 rounded-full bg-white shadow-sm" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* User-Specific Policies */}
      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
          <User className="w-5 h-5 text-primary-600" /> My Policies
        </h2>
        <div className="space-y-2">
          {userPolicies.map(p => (
            <div key={p.id} className="flex items-center justify-between py-2.5 px-3 rounded-lg bg-gray-50/50">
              <div>
                <p className="text-sm font-medium text-foreground">{p.name}</p>
                <p className="text-xs text-muted-foreground">{p.description}</p>
              </div>
              <button
                onClick={() => toggleUser(p.id)}
                className={`w-10 h-5 rounded-full flex items-center px-0.5 transition-all ${p.enabled ? 'bg-primary-600 justify-end' : 'bg-gray-300 justify-start'}`}
              >
                <div className="w-4 h-4 rounded-full bg-white shadow-sm" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* Actions */}
      <div className="flex items-center justify-between">
        <button onClick={() => navigate('/dashboard')} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">
          Cancel
        </button>
        <button
          onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/source-analysis'); }}
          className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2"
        >
          Start Analysis <ChevronRight className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};

export default PipelineStep1;
