import React, { useState, useEffect } from 'react';
import { Check, AlertCircle, Clock } from 'lucide-react';

export interface LayerCheckItem {
  id: string;
  label: string;
  status: 'pending' | 'running' | 'passed' | 'failed';
  duration?: number;
  message?: string;
}

interface AnimatedLayerCheckProps {
  layers: LayerCheckItem[];
  staggerDelay?: number;
}

export const AnimatedLayerCheck: React.FC<AnimatedLayerCheckProps> = ({
  layers,
  staggerDelay = 300,
}) => {
  const [revealedIndices, setRevealedIndices] = useState<Set<number>>(new Set());

  useEffect(() => {
    layers.forEach((_, index) => {
      const timer = setTimeout(() => {
        setRevealedIndices((prev) => new Set([...prev, index]));
      }, index * staggerDelay);
      return () => clearTimeout(timer);
    });
  }, [layers, staggerDelay]);

  return (
    <div className="space-y-3">
      {layers.map((layer, index) => (
        <div
          key={layer.id}
          className={`nephele-card p-4 border transition-all duration-500 ${
            revealedIndices.has(index) ? 'opacity-100 animate-fade-slide-in' : 'opacity-0 translate-y-4'
          } ${
            layer.status === 'passed'
              ? 'border-nephele-success/30 bg-nephele-success/5'
              : layer.status === 'failed'
              ? 'border-nephele-error/30 bg-nephele-error/5'
              : layer.status === 'running'
              ? 'border-nephele-cyan/30 bg-nephele-cyan/5'
              : 'border-gray-200'
          }`}
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-3">
              <div
                className={`w-8 h-8 rounded-full flex items-center justify-center ${
                  layer.status === 'passed'
                    ? 'bg-nephele-success/10 text-nephele-success'
                    : layer.status === 'failed'
                    ? 'bg-nephele-error/10 text-nephele-error'
                    : layer.status === 'running'
                    ? 'bg-nephele-cyan/10 text-nephele-cyan'
                    : 'bg-gray-100 text-gray-400'
                }`}
              >
                {layer.status === 'passed' ? (
                  <Check className="w-4 h-4" />
                ) : layer.status === 'failed' ? (
                  <AlertCircle className="w-4 h-4" />
                ) : layer.status === 'running' ? (
                  <Clock className="w-4 h-4 animate-spin" />
                ) : (
                  <div className="w-2 h-2 rounded-full bg-current opacity-30" />
                )}
              </div>
              <div>
                <p className="font-medium text-foreground">{layer.label}</p>
                {layer.message && <p className="text-xs text-muted-foreground mt-0.5">{layer.message}</p>}
              </div>
            </div>
            <div className="flex items-center gap-2">
              {layer.duration && <span className="text-xs text-muted-foreground">{layer.duration}s</span>}
              <span
                className={`text-xs font-semibold px-2.5 py-1 rounded-full ${
                  layer.status === 'passed'
                    ? 'bg-nephele-success/10 text-nephele-success'
                    : layer.status === 'failed'
                    ? 'bg-nephele-error/10 text-nephele-error'
                    : layer.status === 'running'
                    ? 'bg-nephele-cyan/10 text-nephele-cyan'
                    : 'bg-gray-100 text-gray-500'
                }`}
              >
                {layer.status.charAt(0).toUpperCase() + layer.status.slice(1)}
              </span>
            </div>
          </div>
        </div>
      ))}
    </div>
  );
};
