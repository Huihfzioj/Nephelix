import React, { useState, useRef, useEffect } from 'react';
import { StatusBadge } from '@/components/shared/StatusBadge';
import { mockPipelineAgents, mockPipelineLogs } from '@/data/mockData';
import { Pause, Play, XCircle, Eye, FileText, Search, Download } from 'lucide-react';
import type { AgentStatus } from '@/types/pipeline-ui';

const PipelineMonitorPage: React.FC = () => {
  const agents = mockPipelineAgents as Array<{ id: string; name: string; status: AgentStatus; progress: number; timeElapsed: string; estimatedRemaining: string; currentTask: string }>;
  const logs = mockPipelineLogs;
  const [logSearch, setLogSearch] = useState('');
  const logRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [logs]);

  const filteredLogs = logs.filter((l) => l.message.toLowerCase().includes(logSearch.toLowerCase()));

  const statusToVariant = (s: AgentStatus) => {
    const map: Record<AgentStatus, string> = { completed: 'completed', running: 'running', queued: 'queued', failed: 'failed', paused: 'paused' };
    return map[s] as 'completed' | 'running' | 'queued' | 'failed' | 'paused';
  };

  const completedCount = agents.filter((a) => a.status === 'completed').length;
  const overallProgress = Math.round(
    (completedCount / agents.length) * 100 +
    agents.filter(a => a.status === 'running').reduce((sum, a) => sum + a.progress / agents.length, 0)
  );

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Pipeline Status</h1>
        <p className="text-sm text-muted-foreground mt-1">Monitor agent execution and pipeline progress</p>
      </div>

      <div className="nephele-card">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-lg font-bold text-foreground">Overall Progress</h2>
          <span className="text-sm font-semibold text-foreground">{overallProgress}%</span>
        </div>
        <div className="h-3 bg-gray-100 rounded-full overflow-hidden">
          <div className="h-full nephele-gradient-cta rounded-full transition-all duration-1000" style={{ width: `${overallProgress}%` }} />
        </div>
        <div className="flex gap-4 mt-3 text-xs text-muted-foreground">
          <span>{completedCount}/{agents.length} completed</span>
          <span>{agents.filter(a => a.status === 'running').length} running</span>
          <span>{agents.filter(a => a.status === 'queued').length} queued</span>
        </div>
      </div>

      <div className="nephele-card">
        <h2 className="text-lg font-bold text-foreground mb-4">Pipeline Timeline</h2>
        <div className="space-y-1">
          {agents.map((agent, i) => (
            <div key={agent.id} className="flex items-center gap-4 py-3 border-b border-gray-100 last:border-b-0">
              <div className="flex flex-col items-center w-6">
                <div className={`w-3 h-3 rounded-full ${
                  agent.status === 'completed' ? 'bg-green-500' :
                  agent.status === 'running' ? 'bg-accent animate-pulse' :
                  agent.status === 'failed' ? 'bg-red-500' : 'bg-gray-300'
                }`} />
                {i < agents.length - 1 && <div className="w-0.5 h-8 bg-gray-200 mt-1" />}
              </div>

              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-semibold text-foreground">{agent.name}</span>
                  <StatusBadge variant={statusToVariant(agent.status)} />
                </div>
                {agent.status === 'running' && (
                  <div className="mt-2">
                    <div className="flex items-center gap-2 mb-1">
                      <div className="flex-1 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                        <div className="h-full nephele-gradient-cta rounded-full transition-all" style={{ width: `${agent.progress}%` }} />
                      </div>
                      <span className="text-xs text-muted-foreground">{agent.progress}%</span>
                    </div>
                    <p className="text-xs text-muted-foreground">{agent.currentTask}</p>
                  </div>
                )}
              </div>

              <div className="text-right shrink-0">
                <p className="text-xs text-muted-foreground">{agent.timeElapsed}</p>
                <p className="text-[10px] text-muted-foreground/60">ETA: {agent.estimatedRemaining}</p>
              </div>

              <div className="flex gap-1 shrink-0">
                {agent.status === 'running' && (
                  <>
                    <button className="p-1.5 rounded-md hover:bg-gray-100 transition-colors" title="Pause"><Pause className="w-3.5 h-3.5 text-muted-foreground" /></button>
                    <button className="p-1.5 rounded-md hover:bg-gray-100 transition-colors" title="Cancel"><XCircle className="w-3.5 h-3.5 text-muted-foreground" /></button>
                  </>
                )}
                {agent.status === 'paused' && (
                  <button className="p-1.5 rounded-md hover:bg-gray-100 transition-colors" title="Resume"><Play className="w-3.5 h-3.5 text-muted-foreground" /></button>
                )}
                <button className="p-1.5 rounded-md hover:bg-gray-100 transition-colors" title="View Details"><Eye className="w-3.5 h-3.5 text-muted-foreground" /></button>
                <button className="p-1.5 rounded-md hover:bg-gray-100 transition-colors" title="View Logs"><FileText className="w-3.5 h-3.5 text-muted-foreground" /></button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="nephele-card p-0 overflow-hidden">
        <div className="flex items-center justify-between p-4 border-b border-gray-200">
          <h2 className="text-lg font-bold text-foreground">Real-Time Logs</h2>
          <div className="flex items-center gap-2">
            <div className="relative">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground" />
              <input className="nephele-input pl-9 w-48" placeholder="Search logs..." value={logSearch} onChange={(e) => setLogSearch(e.target.value)} />
            </div>
            <button className="p-2 rounded-lg hover:bg-gray-100 transition-colors" title="Download Logs"><Download className="w-4 h-4 text-muted-foreground" /></button>
          </div>
        </div>
        <div ref={logRef} className="max-h-80 overflow-y-auto p-4 bg-[#0f2133] font-mono text-xs space-y-1">
          {filteredLogs.map((log, i) => {
            const colors: Record<string, string> = {
              info: 'text-sky-400',
              success: 'text-green-400',
              warning: 'text-yellow-400',
              error: 'text-red-400',
            };
            return (
              <div key={i} className="flex gap-3">
                <span className="text-gray-500 shrink-0">[{log.timestamp}]</span>
                <span className={colors[log.level] || 'text-gray-300'}>{log.message}</span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};

export default PipelineMonitorPage;
