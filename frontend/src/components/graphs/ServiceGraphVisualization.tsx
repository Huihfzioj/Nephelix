import React, { useCallback, useMemo, useState } from 'react';
import {
  ReactFlow,
  Background,
  Controls,
  MiniMap,
  useNodesState,
  useEdgesState,
  type Node,
  type Edge,
  Handle,
  Position,
  MarkerType,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import type { Service, ServiceEdge as ServiceEdgeType } from '@/types/analysis';
import { useAppStore } from '@/store/appStore';
import { Database, HardDrive, Radio, Globe, Server } from 'lucide-react';

const protocolColors: Record<string, string> = {
  http: '#38CAFF',
  grpc: '#009FC3',
  kafka: '#FFA500',
  database: '#4DA6D6',
  redis: '#87CEEB',
};

const protocolStyles: Record<string, string> = {
  http: '0',
  grpc: '0',
  kafka: '8 4',
  database: '0',
  redis: '4 2',
};

const ServiceNodeComponent: React.FC<{ data: Record<string, unknown> }> = ({ data: rawData }) => {
  const data = rawData as unknown as Service;
  const isExternal = data.type === 'external';
  const iconMap: Record<string, React.ReactNode> = {
    database: <Database className="w-5 h-5" />,
    cache: <HardDrive className="w-5 h-5" />,
    queue: <Radio className="w-5 h-5" />,
    storage: <Globe className="w-5 h-5" />,
  };

  return (
    <div
      className={`px-4 py-3 rounded-xl min-w-[140px] text-center transition-shadow hover:shadow-xl ${
        isExternal
          ? 'bg-gray-100 border-2 border-dashed border-blue-400'
          : 'nephele-gradient-cta text-white shadow-lg'
      }`}
    >
      <Handle type="target" position={Position.Top} className="!bg-cyan-500 !w-2 !h-2" />
      <div className="flex flex-col items-center gap-1">
        <span className={isExternal ? 'text-blue-500' : 'text-white'}>
          {isExternal ? (iconMap[data.serviceType || ''] || <Server className="w-5 h-5" />) : <Server className="w-5 h-5" />}
        </span>
        <span className={`text-xs font-bold ${isExternal ? 'text-gray-800' : 'text-white'}`}>
          {data.name}
        </span>
        {!isExternal && (
          <span className="text-[10px] opacity-80 text-white">
            {data.language} · {data.framework}
          </span>
        )}
        {isExternal && data.version && (
          <span className="text-[10px] text-gray-500">v{data.version}</span>
        )}
      </div>
      <Handle type="source" position={Position.Bottom} className="!bg-cyan-500 !w-2 !h-2" />
    </div>
  );
};

const nodeTypes = { serviceNode: ServiceNodeComponent };

interface ServiceGraphProps {
  services: Service[];
  edges: ServiceEdgeType[];
}

export const ServiceGraphVisualization: React.FC<ServiceGraphProps> = ({ services, edges: serviceEdges }) => {
  const { setSelectedService, setSelectedEdge, showExternalServices } = useAppStore();
  const [hoveredEdge, setHoveredEdge] = useState<string | null>(null);

  const filteredServices = useMemo(
    () => (showExternalServices ? services : services.filter((s) => s.type === 'service')),
    [services, showExternalServices]
  );

  const filteredEdges = useMemo(
    () => serviceEdges.filter((e) => filteredServices.some((s) => s.id === e.source) && filteredServices.some((s) => s.id === e.target)),
    [serviceEdges, filteredServices]
  );

  const initialNodes: Node[] = useMemo(() => {
    const svcNodes = filteredServices.filter((s) => s.type === 'service');
    const extNodes = filteredServices.filter((s) => s.type === 'external');
    const spacing = Math.max(180, Math.min(250, 800 / (svcNodes.length + 1)));
    const extSpacing = Math.max(180, Math.min(280, 1000 / (extNodes.length + 1)));
    return [
      ...svcNodes.map((s, i) => ({
        id: s.id,
        type: 'serviceNode' as const,
        position: { x: 100 + i * spacing, y: 50 + (i % 2) * 150 },
        data: { ...s } as unknown as Record<string, unknown>,
      })),
      ...extNodes.map((s, i) => ({
        id: s.id,
        type: 'serviceNode' as const,
        position: { x: 100 + i * extSpacing, y: 400 },
        data: { ...s } as unknown as Record<string, unknown>,
      })),
    ];
  }, [filteredServices]);

  const initialEdges: Edge[] = useMemo(
    () =>
      filteredEdges.map((e) => ({
        id: e.id,
        source: e.source,
        target: e.target,
        animated: e.isCritical,
        style: {
          stroke: protocolColors[e.protocol] || '#999',
          strokeWidth: e.isCritical ? 3 : 2,
          strokeDasharray: protocolStyles[e.protocol] || '0',
          opacity: hoveredEdge && hoveredEdge !== e.id ? 0.3 : 1,
        },
        label: `${e.protocol.toUpperCase()} · ${e.frequencyPerSec}/s`,
        labelStyle: { fontSize: 10, fill: '#15313D' },
        labelBgStyle: { fill: '#fff', fillOpacity: 0.9 },
        labelBgPadding: [4, 2] as [number, number],
        markerEnd: { type: MarkerType.ArrowClosed, color: protocolColors[e.protocol] || '#999' },
      })),
    [filteredEdges, hoveredEdge]
  );

  const [nodes, , onNodesChange] = useNodesState(initialNodes);
  const [rfEdges, , onEdgesChange] = useEdgesState(initialEdges);

  const onNodeClick = useCallback(
    (_: React.MouseEvent, node: Node) => {
      const svc = services.find((s) => s.id === node.id);
      if (svc) setSelectedService(svc);
    },
    [services, setSelectedService]
  );

  const onEdgeClick = useCallback(
    (_: React.MouseEvent, edge: Edge) => {
      const sEdge = serviceEdges.find((e) => e.id === edge.id);
      if (sEdge) setSelectedEdge(sEdge);
    },
    [serviceEdges, setSelectedEdge]
  );

  return (
    <div className="w-full overflow-hidden rounded-xl border border-gray-200 h-[400px] md:h-[500px] relative">
      <ReactFlow
        nodes={nodes}
        edges={rfEdges}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onNodeClick={onNodeClick}
        onEdgeClick={onEdgeClick}
        onEdgeMouseEnter={(_, edge) => setHoveredEdge(edge.id)}
        onEdgeMouseLeave={() => setHoveredEdge(null)}
        nodeTypes={nodeTypes}
        fitView
        className="bg-gray-50 w-full h-full"
      >
        <Background color="#e2e8f0" gap={20} />
        <Controls className="!bg-white !border-gray-200 !shadow-lg" />
        <MiniMap
          nodeColor={(n) => {
            const d = n.data as unknown as Service;
            return d.type === 'external' ? '#87CEEB' : '#38CAFF';
          }}
          className="!bg-white !border-gray-200"
        />
      </ReactFlow>
    </div>
  );
};
