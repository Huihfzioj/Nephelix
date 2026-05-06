import React, { useState, useEffect } from 'react';
import { mockAnalysis } from '@/data/mockData';
import { useNavigate } from 'react-router-dom';
import { ChevronRight, Network, List, Package, Loader2 } from 'lucide-react';
import { ServiceGraphVisualization } from '@/components/graphs/ServiceGraphVisualization';
import { useAppStore } from '@/store/appStore';
import { StatusBadge } from '@/components/shared/StatusBadge';
import { useToast } from '@/hooks/use-toast';
import { SandboxAnimation } from '@/components/shared/SandboxAnimation';

const PipelineStep3: React.FC = () => {
  const navigate = useNavigate();
  const { toast } = useToast();
  const analysis = mockAnalysis;
  const { setSelectedService, showExternalServices, setShowExternalServices } = useAppStore();
  const [showContent, setShowContent] = useState(false);
  const [showSandboxDestruction, setShowSandboxDestruction] = useState(false);
  const [sandboxPhase, setSandboxPhase] = useState<'destroying' | 'complete'>('destroying');

  useEffect(() => { window.scrollTo(0, 0); }, []);

  useEffect(() => {
    const t = setTimeout(() => setShowContent(true), 2500);
    return () => clearTimeout(t);
  }, []);

  useEffect(() => {
    const t1 = setTimeout(() => setShowSandboxDestruction(true), 5000);
    const t2 = setTimeout(() => setSandboxPhase('complete'), 7000);
    const t3 = setTimeout(() => setShowSandboxDestruction(false), 8500);
    return () => { clearTimeout(t1); clearTimeout(t2); clearTimeout(t3); };
  }, []);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-foreground">Code Architecture Analysis</h1>
          <p className="text-sm text-muted-foreground mt-1">Review and validate the extracted microservices architecture</p>
        </div>
        {!showContent && (
          <div className="flex items-center gap-2">
            <Loader2 className="w-4 h-4 animate-spin text-accent" />
            <span className="text-xs text-muted-foreground">Analyzing architecture...</span>
          </div>
        )}
      </div>

      {showSandboxDestruction && (
        <SandboxAnimation phase={sandboxPhase} message="Finalizing analysis and destroying sandbox..." />
      )}

      {showContent && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
            {[
              { label: 'Repository', value: analysis.repositoryName },
              { label: 'Language', value: analysis.primaryLanguage },
              { label: 'Architecture', value: analysis.architectureType },
              { label: 'Services', value: String(analysis.services.length) },
              { label: 'Dependencies', value: String(analysis.dependencies.length) },
            ].map(s => (
              <div key={s.label} className="nephele-card p-3">
                <p className="text-xs text-muted-foreground">{s.label}</p>
                <p className="text-sm font-semibold text-foreground mt-0.5">{s.value}</p>
              </div>
            ))}
          </div>

          <div className="flex gap-2 flex-wrap">
            {analysis.frameworksDetected.map(f => (
              <span key={f.name} className="nephele-badge bg-accent/10 text-accent">{f.name} {f.version}</span>
            ))}
          </div>

          <div className="nephele-card" style={{ height: 540 }}>
            <div className="flex items-center justify-between mb-3">
              <h2 className="text-lg font-semibold text-foreground flex items-center gap-2">
                <Network className="w-5 h-5 text-accent" /> Service Architecture
              </h2>
              <button
                onClick={() => setShowExternalServices(!showExternalServices)}
                className={`text-xs px-3 py-1.5 rounded-lg transition-colors ${showExternalServices ? 'bg-accent/10 text-accent' : 'bg-gray-100 text-gray-600'}`}
              >
                {showExternalServices ? 'Hide' : 'Show'} External Services
              </button>
            </div>
            <div style={{ height: 460 }}>
              <ServiceGraphVisualization
                services={showExternalServices ? analysis.services : analysis.services.filter(s => s.type === 'service')}
                edges={analysis.edges}
              />
            </div>
          </div>

          <div className="nephele-card">
            <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
              <List className="w-5 h-5 text-accent" /> Services
            </h2>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-gray-200">
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Name</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Language</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Framework</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">CPU</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Memory</th>
                    <th className="text-left py-2 px-3 font-semibold text-foreground">Criticality</th>
                  </tr>
                </thead>
                <tbody>
                  {analysis.services.filter(s => s.type === 'service').map(s => (
                    <tr key={s.id} className="border-b border-gray-100 hover:bg-gray-50 cursor-pointer" onClick={() => setSelectedService(s)}>
                      <td className="py-2.5 px-3 font-medium text-foreground">{s.name}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.language}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.framework}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.cpu}</td>
                      <td className="py-2.5 px-3 text-muted-foreground">{s.memory}</td>
                      <td className="py-2.5 px-3">
                        <StatusBadge variant={s.criticality === 'high' ? 'failed' : s.criticality === 'medium' ? 'running' : 'completed'} label={s.criticality} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="nephele-card">
            <h2 className="text-lg font-semibold text-foreground mb-4 flex items-center gap-2">
              <Package className="w-5 h-5 text-accent" /> Dependencies
            </h2>
            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2">
              {analysis.dependencies.map(d => (
                <div key={d.name} className="p-3 rounded-lg bg-gray-50 border border-gray-100">
                  <p className="text-sm font-medium text-foreground">{d.name}</p>
                  <p className="text-xs text-muted-foreground">{d.version} · {d.type}</p>
                </div>
              ))}
            </div>
          </div>

          <div className="flex items-center justify-between">
            <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/source-analysis'); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">Back</button>
            <div className="flex gap-3">
              <button onClick={() => toast({ title: 'Edit Services', description: 'Service editor coming soon!' })} className="px-6 py-2.5 rounded-lg text-sm font-medium border border-blue-400 text-blue-500 hover:bg-blue-50 transition-colors">Edit Services</button>
              <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/terraform'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2">
                Approve & Generate Terraform <ChevronRight className="w-4 h-4" />
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
};

export default PipelineStep3;
