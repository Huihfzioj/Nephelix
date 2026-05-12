import React, { useState, useEffect } from 'react';
import { mockTerraformGeneration } from '@/data/mockData';
import { useNavigate } from 'react-router-dom';
import { ChevronRight, Check, Loader2 } from 'lucide-react';
import { CodeBlock } from '@/components/shared/CodeBlock';
import { AnimatedLayerCheck, type LayerCheckItem } from '@/components/shared/AnimatedLayerCheck';

const PipelineStep4: React.FC = () => {
  const navigate = useNavigate();
  const gen = mockTerraformGeneration;
  const [activeFile, setActiveFile] = useState('main.tf');
  const [showCode, setShowCode] = useState(false);
  const [showValidation, setShowValidation] = useState(false);

  useEffect(() => { window.scrollTo(0, 0); }, []);

  useEffect(() => {
    const t = setTimeout(() => setShowCode(true), 3000);
    return () => clearTimeout(t);
  }, []);

  useEffect(() => {
    if (!showCode) return;
    const t = setTimeout(() => setShowValidation(true), 2000);
    return () => clearTimeout(t);
  }, [showCode]);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Terraform Generation</h1>
        <p className="text-sm text-muted-foreground mt-1">Infrastructure as Code generated and validated</p>
      </div>

      {!showCode && (
        <div className="flex flex-col items-center justify-center py-20 space-y-4">
          <div className="w-12 h-12 rounded-lg bg-accent/10 flex items-center justify-center">
            <Loader2 className="w-6 h-6 text-accent animate-spin" />
          </div>
          <div className="text-center">
            <p className="text-lg font-semibold text-foreground">Generating Terraform</p>
            <p className="text-sm text-muted-foreground mt-1">Analyzing architecture and generating infrastructure code...</p>
          </div>
        </div>
      )}

      {showCode && (
        <div>
          <h2 className="text-lg font-semibold text-foreground mb-4">Generated Terraform</h2>
          <div className="flex gap-1 mb-4">
            {Object.keys(gen.generatedFiles).map(file => (
              <button key={file} onClick={() => setActiveFile(file)} className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${activeFile === file ? 'bg-accent/10 text-accent' : 'text-muted-foreground hover:bg-gray-100'}`}>
                {file}
              </button>
            ))}
          </div>
          <CodeBlock code={(gen.generatedFiles as Record<string, string>)[activeFile]} language="hcl" fileName={activeFile} />
        </div>
      )}

      {showCode && showValidation && (
        <div className="border-t border-gray-200 pt-6">
          <h2 className="text-lg font-semibold text-foreground mb-4">Validation Results</h2>
          <AnimatedLayerCheck
            layers={gen.validationLayers.map((layer): LayerCheckItem => ({
              id: layer.layer,
              label: `${layer.layer.charAt(0).toUpperCase() + layer.layer.slice(1)} Check`,
              status: layer.status as 'passed' | 'failed' | 'running' | 'pending',
              duration: layer.duration,
              message: layer.status === 'passed' ? `${layer.checks || 0} checks passed` : layer.status === 'failed' ? 'Validation failed' : undefined,
            }))}
            staggerDelay={400}
          />
          <div className="nephele-card mt-4">
            <div className="p-4 rounded-lg bg-nephele-success/5 border border-nephele-success/20">
              <p className="text-sm font-medium text-nephele-success flex items-center gap-2 animate-fade-in">
                <Check className="w-4 h-4" /> VALIDATION PASSED — {gen.totalLines} lines generated
              </p>
            </div>
          </div>
        </div>
      )}

      {showCode && showValidation && (
        <div className="flex items-center justify-between">
          <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/architecture'); }} className="px-6 py-2.5 rounded-lg text-sm font-medium text-muted-foreground hover:bg-gray-100 transition-colors">Back</button>
          <button onClick={() => { window.scrollTo(0, 0); navigate('/pipeline/iac-security'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all flex items-center gap-2">
            Proceed to Security Audit <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}
    </div>
  );
};

export default PipelineStep4;
