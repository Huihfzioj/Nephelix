import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

// Mock the auth helper + API client (aliases resolve to the same module the
// component imports relatively, so the mock applies).
vi.mock('@/api/policyApi', () => ({ getAuthIds: () => ({ userId: 'u1', orgId: null }) }));

const listDeployments = vi.fn();
const destroyDeployment = vi.fn();
vi.mock('@/api/client', () => ({
  apiClient: {
    listDeployments: (...a: unknown[]) => listDeployments(...a),
    destroyDeployment: (...a: unknown[]) => destroyDeployment(...a),
  },
}));

import DeploymentsPage from '@/pages/DeploymentsPage';

const run = (over: Record<string, unknown> = {}) => ({
  run_id: 'run-1', repo_url: 'https://github.com/me/app', repository_name: 'app',
  status: 'completed', stage: 'done', progress: 100, cloud_provider: 'azure',
  user_id: 'u1', artifact_count: 0, deployment_status: 'live',
  updated_at: '2026-06-05T10:00:00Z', ...over,
});

const renderPage = () => render(<MemoryRouter><DeploymentsPage /></MemoryRouter>);

describe('DeploymentsPage', () => {
  beforeEach(() => {
    listDeployments.mockResolvedValue({ total: 1, runs: [run()] });
    destroyDeployment.mockResolvedValue({ run_id: 'run-1', status: 'destroying', message: '' });
  });

  it('lists live deployments with their status', async () => {
    renderPage();
    expect(await screen.findByText('app')).toBeInTheDocument();
    expect(screen.getByText('Live')).toBeInTheDocument();
    expect(listDeployments).toHaveBeenCalledWith({ userId: 'u1', orgId: null });
  });

  it('shows the empty state when there are no deployments', async () => {
    listDeployments.mockResolvedValue({ total: 0, runs: [] });
    renderPage();
    expect(await screen.findByText(/No deployments yet/i)).toBeInTheDocument();
  });

  it('surfaces a failed teardown error on the row', async () => {
    listDeployments.mockResolvedValue({
      total: 1, runs: [run({ deployment_error: 'terraform destroy failed: dep lock' })],
    });
    renderPage();
    expect(await screen.findByText(/Last teardown failed: terraform destroy failed/i)).toBeInTheDocument();
  });

  it('tears down only after confirming', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('app');

    await user.click(screen.getByRole('button', { name: 'Destroy' }));      // row button → opens modal
    expect(await screen.findByText(/Destroy infrastructure\?/i)).toBeInTheDocument();
    expect(destroyDeployment).not.toHaveBeenCalled();                       // not yet

    const destroyButtons = screen.getAllByRole('button', { name: 'Destroy' });
    await user.click(destroyButtons[destroyButtons.length - 1]);            // modal confirm
    await waitFor(() => expect(destroyDeployment).toHaveBeenCalledWith('run-1'));
  });

  it('does not show a Destroy button for already rolled-back deployments', async () => {
    listDeployments.mockResolvedValue({ total: 1, runs: [run({ deployment_status: 'rolled_back' })] });
    renderPage();
    await screen.findByText('app');
    expect(screen.getByText('Rolled back')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Destroy' })).not.toBeInTheDocument();
  });
});
