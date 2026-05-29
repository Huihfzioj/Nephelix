/**
 * Shared hook for the 8-step pipeline wizard.
 *
 * Every step from #2 onwards lives under `/pipeline/:runId/...` and reads
 * the *live* pipeline state from this hook.  The backend exposes one
 * polling endpoint (`GET /api/v1/pipeline/status/{runId}`) that progresses
 * a single run through stages; the wizard layers a guided view on top.
 *
 * `current` step is derived from `stage`/`status` so deep-linking to a
 * later step before that stage has completed gracefully shows a "waiting"
 * state instead of stale UI.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { apiClient, PipelineStatusResponse } from '@/api/client';

export type PipelineUiStage =
  | 'queued'
  | 'analyzing'                       // code_intelligence / source_security_scan / cleanup / cloud_selector
  | 'proposing_architecture'          // architecture_proposer running
  | 'awaiting_architecture_approval'  // paused at Step-3 gate
  | 'generating_iac'                  // iac_generator
  | 'iac_audit'                       // iac_security_scan
  | 'awaiting_approval'               // human_approval gate (Step 6)
  | 'deploying'                       // observability + finops post-deploy
  | 'completed'
  | 'failed';

/**
 * Map the backend's raw `stage` string to a coarse wizard-step bucket so
 * each PipelineStepN component can ask "has my stage completed yet?".
 */
function uiStageFromBackend(status: string, stage: string): PipelineUiStage {
  if (status === 'failed') return 'failed';
  if (status === 'awaiting_architecture_approval') return 'awaiting_architecture_approval';
  if (status === 'awaiting_approval') return 'awaiting_approval';
  if (status === 'completed') return 'completed';
  if (!stage || stage === 'queued') return 'queued';
  if (stage === 'architecture_proposer') return 'proposing_architecture';
  if (stage === 'iac_generator') return 'generating_iac';
  if (
    stage === 'iac_security_scan' ||
    stage === 'security_compliance'
  ) return 'iac_audit';
  if (
    stage === 'observability' ||
    stage === 'finops' ||
    stage === 'done'
  ) return 'deploying';
  return 'analyzing';
}

export interface PipelineRunSnapshot {
  runId: string | null;
  loading: boolean;             // first poll in flight
  error: string | null;         // network / API error (not a pipeline failure)
  data: PipelineStatusResponse | null;
  uiStage: PipelineUiStage;
  refetch: () => Promise<void>;
}

export function usePipelineRun(runId: string | null | undefined): PipelineRunSnapshot {
  const [data, setData] = useState<PipelineStatusResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(Boolean(runId));
  const [error, setError] = useState<string | null>(null);
  // Stop polling once the run reaches a terminal state.  Without this
  // the wizard keeps hammering the API after the user navigates away
  // from a completed run that's still mounted.
  const pollingRef = useRef<number | null>(null);

  const fetchOnce = useCallback(async () => {
    if (!runId) return;
    try {
      const next = await apiClient.getPipelineStatus(runId);
      setData(next);
      setError(null);
      if (
        next.status === 'completed' ||
        next.status === 'failed' ||
        next.status === 'awaiting_approval' ||
        // Polling can stop at the architecture gate too — until the user
        // submits a decision the state won't change, and Step 3 calls
        // refetch() after POSTing to the approval endpoint.
        next.status === 'awaiting_architecture_approval'
      ) {
        if (pollingRef.current) {
          window.clearInterval(pollingRef.current);
          pollingRef.current = null;
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch pipeline status');
    } finally {
      setLoading(false);
    }
  }, [runId]);

  useEffect(() => {
    if (!runId) return;
    // First fetch is immediate so the UI doesn't wait 2s for the first paint.
    fetchOnce();
    pollingRef.current = window.setInterval(fetchOnce, 2000);
    return () => {
      if (pollingRef.current) {
        window.clearInterval(pollingRef.current);
        pollingRef.current = null;
      }
    };
  }, [runId, fetchOnce]);

  const uiStage = uiStageFromBackend(data?.status ?? '', data?.stage ?? '');

  return {
    runId: runId ?? null,
    loading,
    error,
    data,
    uiStage,
    refetch: fetchOnce,
  };
}
