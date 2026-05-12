import React, { useEffect, useState } from 'react';
import { Container } from 'lucide-react';

type SandboxPhase = 'creating' | 'running' | 'destroying' | 'complete';

interface SandboxAnimationProps {
  phase: SandboxPhase;
  message?: string;
}

export const SandboxAnimation: React.FC<SandboxAnimationProps> = ({
  phase,
  message = 'Processing...',
}) => {
  const [displayPhase, setDisplayPhase] = useState<SandboxPhase>(phase);

  useEffect(() => {
    setDisplayPhase(phase);
  }, [phase]);

  const isDestroying = displayPhase === 'destroying';
  const isCreating = displayPhase === 'creating' || displayPhase === 'running';

  return (
    <div className="flex flex-col items-center justify-center py-12 space-y-6">
      <div className="relative w-32 h-32">
        <div
          className={`absolute inset-0 rounded-2xl animate-sandbox-glow transition-all duration-500 ${
            isDestroying ? 'opacity-0 scale-75' : 'opacity-100 scale-100'
          }`}
        />
        <div
          className={`absolute inset-0 rounded-2xl border-2 border-nephele-cyan bg-nephele-cyan/5 flex items-center justify-center transition-all duration-500 ${
            isCreating ? 'animate-scale-up' : 'animate-scale-down'
          }`}
        >
          <Container
            className={`w-16 h-16 text-nephele-cyan transition-all duration-500 ${
              displayPhase === 'running' || displayPhase === 'creating' ? 'animate-spin-slow' : ''
            }`}
          />
        </div>
        {isCreating && (
          <>
            <div className="absolute top-0 left-0 w-4 h-4 border-t-2 border-l-2 border-nephele-cyan rounded-tl-lg animate-fade-in" />
            <div className="absolute top-0 right-0 w-4 h-4 border-t-2 border-r-2 border-nephele-cyan rounded-tr-lg animate-fade-in" />
            <div className="absolute bottom-0 left-0 w-4 h-4 border-b-2 border-l-2 border-nephele-cyan rounded-bl-lg animate-fade-in" />
            <div className="absolute bottom-0 right-0 w-4 h-4 border-b-2 border-r-2 border-nephele-cyan rounded-br-lg animate-fade-in" />
          </>
        )}
      </div>

      <div className="space-y-3 text-center">
        <p className="text-lg font-semibold text-foreground animate-fade-in">{message}</p>
        <div className="flex items-center justify-center gap-2">
          {(['creating', 'running', 'destroying'] as const).map((p) => (
            <div
              key={p}
              className={`w-2 h-2 rounded-full transition-all duration-300 ${
                displayPhase === p ? 'bg-nephele-cyan scale-150' : 'bg-gray-300'
              }`}
            />
          ))}
        </div>
      </div>

      <div className="w-24 h-0.5 bg-gradient-to-r from-transparent via-nephele-cyan to-transparent rounded-full animate-pulse" />
    </div>
  );
};
