import React, { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { Check, Monitor, DollarSign, FileText, Bell } from 'lucide-react';

const postDeployItems = [
  { icon: Monitor, label: 'CloudWatch Dashboards', desc: 'Created and configured', status: 'done' },
  { icon: Bell, label: 'Alert Rules', desc: 'CPU > 80%, Memory > 85%, Error rate > 1%', status: 'done' },
  { icon: DollarSign, label: 'Cost Tracking', desc: 'Billing data collection started', status: 'done' },
  { icon: FileText, label: 'Documentation', desc: 'Architecture diagram, deployment guide generated', status: 'done' },
];

const PipelineStep8: React.FC = () => {
  const navigate = useNavigate();

  useEffect(() => { window.scrollTo(0, 0); }, []);

  return (
    <div className="max-w-3xl mx-auto space-y-6">
      <div className="text-center">
        <div className="w-16 h-16 rounded-full bg-accent/10 flex items-center justify-center mx-auto mb-4">
          <Check className="w-8 h-8 text-accent" />
        </div>
        <h1 className="text-2xl font-bold text-foreground">Post-Deployment Setup Complete</h1>
        <p className="text-sm text-muted-foreground mt-2">All monitoring, alerts, and tracking have been configured</p>
      </div>

      <div className="nephele-card">
        <div className="space-y-4">
          {postDeployItems.map(item => (
            <div key={item.label} className="flex items-center gap-4 p-3 rounded-lg bg-gray-50">
              <div className="w-10 h-10 rounded-full bg-accent/10 flex items-center justify-center">
                <item.icon className="w-5 h-5 text-accent" />
              </div>
              <div className="flex-1">
                <p className="text-sm font-medium text-foreground">{item.label}</p>
                <p className="text-xs text-muted-foreground">{item.desc}</p>
              </div>
              <div className="w-6 h-6 rounded-full bg-accent/10 flex items-center justify-center">
                <Check className="w-3.5 h-3.5 text-accent" />
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-semibold text-foreground mb-3">Configured Alerts</h2>
        <div className="space-y-2">
          {[
            { metric: 'CPU Utilization', threshold: '> 80%', severity: 'Warning' },
            { metric: 'Memory Usage', threshold: '> 85%', severity: 'Warning' },
            { metric: 'Error Rate', threshold: '> 1%', severity: 'Critical' },
            { metric: 'Latency P99', threshold: '> 500ms', severity: 'Warning' },
          ].map(alert => (
            <div key={alert.metric} className="flex items-center justify-between py-2 text-sm">
              <span className="text-foreground">{alert.metric}</span>
              <div className="flex items-center gap-3">
                <span className="text-muted-foreground">{alert.threshold}</span>
                <span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${
                  alert.severity === 'Critical' ? 'bg-red-100 text-red-600' : 'bg-yellow-100 text-yellow-600'
                }`}>{alert.severity}</span>
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="flex items-center justify-center gap-4 flex-wrap">
        <button onClick={() => { window.scrollTo(0, 0); navigate('/observability'); }} className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-accent text-accent hover:bg-accent/5 transition-colors flex items-center gap-2">
          <Monitor className="w-4 h-4" /> Go to Observability
        </button>
        <button onClick={() => { window.scrollTo(0, 0); navigate('/costs'); }} className="px-6 py-3 rounded-full text-sm font-semibold border-2 border-gray-400 text-gray-600 hover:bg-gray-50 transition-colors flex items-center gap-2">
          <DollarSign className="w-4 h-4" /> Go to FinOps
        </button>
        <button onClick={() => { window.scrollTo(0, 0); navigate('/dashboard'); }} className="nephele-gradient-cta text-white px-8 py-3 rounded-full font-semibold shadow-lg hover:brightness-110 transition-all">
          Back to Dashboard
        </button>
      </div>
    </div>
  );
};

export default PipelineStep8;
