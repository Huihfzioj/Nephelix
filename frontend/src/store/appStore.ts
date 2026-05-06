import { create } from 'zustand';
import type { Service, ServiceEdge } from '@/types/analysis';

interface AppState {
  selectedService: Service | null;
  selectedEdge: ServiceEdge | null;
  showExternalServices: boolean;
  setSelectedService: (s: Service | null) => void;
  setSelectedEdge: (e: ServiceEdge | null) => void;
  setShowExternalServices: (v: boolean) => void;
}

export const useAppStore = create<AppState>((set) => ({
  selectedService: null,
  selectedEdge: null,
  showExternalServices: true,
  setSelectedService: (s) => set({ selectedService: s }),
  setSelectedEdge: (e) => set({ selectedEdge: e }),
  setShowExternalServices: (v) => set({ showExternalServices: v }),
}));
