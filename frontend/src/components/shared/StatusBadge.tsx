import React from 'react';

type BadgeVariant = 'running' | 'completed' | 'failed' | 'queued' | 'paused' | 'critical' | 'high' | 'medium' | 'low' | 'pass' | 'warning' | 'info';

const variantStyles: Record<BadgeVariant, string> = {
  running:   'bg-cyan-500/10 text-cyan-600',
  completed: 'bg-green-500/10 text-green-600',
  failed:    'bg-red-500/10 text-red-600',
  queued:    'bg-amber-500/10 text-amber-600',
  paused:    'bg-gray-100 text-gray-500',
  critical:  'bg-red-500/10 text-red-600',
  high:      'bg-orange-100 text-orange-600',
  medium:    'bg-amber-500/10 text-amber-600',
  low:       'bg-blue-500/10 text-blue-600',
  pass:      'bg-green-500/10 text-green-600',
  warning:   'bg-amber-500/10 text-amber-600',
  info:      'bg-blue-500/10 text-blue-600',
};

const variantIcons: Record<BadgeVariant, string> = {
  running:   '⟳',
  completed: '✓',
  failed:    '✕',
  queued:    '◷',
  paused:    '⏸',
  critical:  '●',
  high:      '●',
  medium:    '●',
  low:       '●',
  pass:      '✓',
  warning:   '⚠',
  info:      'ℹ',
};

interface StatusBadgeProps {
  variant: BadgeVariant;
  label?: string;
  showIcon?: boolean;
  className?: string;
}

export const StatusBadge: React.FC<StatusBadgeProps> = ({
  variant,
  label,
  showIcon = true,
  className = '',
}) => (
  <span className={`nephele-badge ${variantStyles[variant]} ${className}`}>
    {showIcon && (
      <span className={variant === 'running' ? 'animate-spin-slow inline-block' : ''}>
        {variantIcons[variant]}
      </span>
    )}
    <span className="capitalize">{label || variant}</span>
  </span>
);
