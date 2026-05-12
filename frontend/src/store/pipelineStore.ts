import { create } from 'zustand';
import { PipelineRun, PipelineStatus } from '../types/index';

interface PipelineStoreState {
  // State
  runs: Record<string, PipelineRun>;
  currentRunId: string | null;
  loading: boolean;
  error: string | null;

  // Actions
  addRun: (run: PipelineRun) => void;
  updateRun: (runId: string, updates: Partial<PipelineRun>) => void;
  setCurrentRun: (runId: string | null) => void;
  setLoading: (loading: boolean) => void;
  setError: (error: string | null) => void;
  clearError: () => void;

  // Queries
  getRun: (runId: string) => PipelineRun | undefined;
  getCurrentRun: () => PipelineRun | undefined;
  getAllRuns: () => PipelineRun[];
  getRunsByStatus: (status: PipelineStatus | string) => PipelineRun[];

  // Batch operations
  clearAllRuns: () => void;
  deleteRun: (runId: string) => void;
}

export const usePipelineStore = create<PipelineStoreState>((set, get) => ({
  // Initial state
  runs: {},
  currentRunId: null,
  loading: false,
  error: null,

  // Actions - Mutations
  addRun: (run) =>
    set((state) => ({
      runs: {
        ...state.runs,
        [run.run_id]: run,
      },
    })),

  updateRun: (runId, updates) =>
    set((state) => {
      const existingRun = state.runs[runId];
      if (!existingRun) {
        console.warn(`[PipelineStore] Attempting to update non-existent run: ${runId}`);
        return state;
      }
      return {
        runs: {
          ...state.runs,
          [runId]: {
            ...existingRun,
            ...updates,
          },
        },
      };
    }),

  setCurrentRun: (runId) => set({ currentRunId: runId }),

  setLoading: (loading) => set({ loading }),

  setError: (error) => set({ error }),

  clearError: () => set({ error: null }),

  // Queries
  getRun: (runId) => {
    const { runs } = get();
    return runs[runId];
  },

  getCurrentRun: () => {
    const { runs, currentRunId } = get();
    if (!currentRunId) return undefined;
    return runs[currentRunId];
  },

  getAllRuns: () => {
    const { runs } = get();
    return Object.values(runs);
  },

  getRunsByStatus: (status) => {
    const { runs } = get();
    return Object.values(runs).filter((run) => run.status === status);
  },

  // Batch operations
  deleteRun: (runId) =>
    set((state) => {
      const { [runId]: _, ...rest } = state.runs;
      const newCurrentRunId = state.currentRunId === runId ? null : state.currentRunId;
      return {
        runs: rest,
        currentRunId: newCurrentRunId,
      };
    }),

  clearAllRuns: () =>
    set({
      runs: {},
      currentRunId: null,
      loading: false,
      error: null,
    }),
}));

// Selectors for optimized re-renders
export const selectAllRuns = (state: PipelineStoreState) => state.getAllRuns();
export const selectCurrentRun = (state: PipelineStoreState) => state.getCurrentRun();
export const selectLoading = (state: PipelineStoreState) => state.loading;
export const selectError = (state: PipelineStoreState) => state.error;
export const selectRunById = (runId: string) => (state: PipelineStoreState) => state.getRun(runId);
