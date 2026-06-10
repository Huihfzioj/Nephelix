import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import Layout from './components/layout/Layout';
import LandingPage from './pages/LandingPage';
import AuthPage from './pages/AuthPage';
import DashboardPage from './pages/DashboardPage';
import MyPoliciesPage from './pages/MyPoliciesPage';
import PolicyGenerationPage from './pages/PolicyGenerationPage';
import NewDeploymentPage from './pages/NewDeploymentPage';
import PipelineStatusPage from './pages/PipelineStatusPage';
import PipelineMonitorPage from './pages/PipelineMonitorPage';
import PipelineStep1 from './pages/pipeline/PipelineStep1';
import PipelineStep2 from './pages/pipeline/PipelineStep2';
import PipelineStep3 from './pages/pipeline/PipelineStep3';
import PipelineStep4 from './pages/pipeline/PipelineStep4';
import PipelineStep5 from './pages/pipeline/PipelineStep5';
import PipelineStep6 from './pages/pipeline/PipelineStep6';
import PipelineStep7 from './pages/pipeline/PipelineStep7';
import PipelineStep8 from './pages/pipeline/PipelineStep8';
import AuditReportPage from './pages/AuditReportPage';
import SecurityAnalysisPage from './pages/SecurityAnalysisPage';
import IaCViewerPage from './pages/IaCViewerPage';
import CostDashboardPage from './pages/CostDashboardPage';
import PoolsPage from './pages/PoolsPage';
import TTLPoliciesPage from './pages/TTLPoliciesPage';
import AnomalyFeedPage from './pages/AnomalyFeedPage';
import OptimizationActionsPage from './pages/OptimizationActionsPage';
import ActivityLogPage from './pages/ActivityLogPage';
import ObservabilityPage from './pages/ObservabilityPage';
import DeploymentsPage from './pages/DeploymentsPage';
import SettingsPage from './pages/SettingsPage';
import InventoryPage from './pages/InventoryPage';
import './App.css';

function App() {
  return (
    <Router>
      <Routes>
        {/* Public routes */}
        <Route path="/" element={<LandingPage />} />
        <Route path="/auth" element={<AuthPage />} />

        {/* Protected routes with layout */}
        <Route element={<Layout />}>
          <Route path="/dashboard" element={<DashboardPage />} />
          <Route path="/policies" element={<MyPoliciesPage />} />
          <Route path="/policy-generation" element={<PolicyGenerationPage />} />
          <Route path="/new-deployment" element={<NewDeploymentPage />} />
          {/* Pipeline wizard.
              Step 1 = setup (no runId yet — user is configuring the run).
              Steps 2–8 are bound to a backend run via :runId in the URL.
              Legacy paths without :runId still resolve to the same
              components; each one treats a missing :runId as an "orphan"
              state and renders a banner pointing back to Step 1. */}
          <Route path="/pipeline/start" element={<PipelineStep1 />} />
          {/* Live, run-bound wizard steps */}
          <Route path="/pipeline/:runId/source-analysis" element={<PipelineStep2 />} />
          <Route path="/pipeline/:runId/architecture"    element={<PipelineStep3 />} />
          <Route path="/pipeline/:runId/terraform"       element={<PipelineStep4 />} />
          <Route path="/pipeline/:runId/iac-security"    element={<PipelineStep5 />} />
          <Route path="/pipeline/:runId/approval"        element={<PipelineStep6 />} />
          <Route path="/pipeline/:runId/deployment"      element={<PipelineStep7 />} />
          <Route path="/pipeline/:runId/post-deploy"     element={<PipelineStep8 />} />
          {/* Legacy unrouted paths — kept so old bookmarks don't 404. */}
          <Route path="/pipeline/source-analysis" element={<PipelineStep2 />} />
          <Route path="/pipeline/architecture"    element={<PipelineStep3 />} />
          <Route path="/pipeline/terraform"       element={<PipelineStep4 />} />
          <Route path="/pipeline/iac-security"    element={<PipelineStep5 />} />
          <Route path="/pipeline/approval"        element={<PipelineStep6 />} />
          <Route path="/pipeline/deployment"      element={<PipelineStep7 />} />
          <Route path="/pipeline/post-deploy"     element={<PipelineStep8 />} />
          <Route path="/pipeline" element={<PipelineMonitorPage />} />
          {/* IMPORTANT: this catch-all sits AFTER the wizard step routes so
              `/pipeline/<uuid>/source-analysis` lands on PipelineStep2, not
              here. */}
          <Route path="/pipeline/:runId" element={<PipelineStatusPage />} />
          <Route path="/audit" element={<SecurityAnalysisPage />} />
          <Route path="/audit/:runId" element={<AuditReportPage />} />
          <Route path="/iac/:runId" element={<IaCViewerPage />} />
          <Route path="/costs" element={<CostDashboardPage />} />
          <Route path="/pools" element={<PoolsPage />} />
          <Route path="/ttl" element={<TTLPoliciesPage />} />
          <Route path="/anomalies" element={<AnomalyFeedPage />} />
          <Route path="/optimization" element={<OptimizationActionsPage />} />
          <Route path="/activity" element={<ActivityLogPage />} />
          <Route path="/observability/:runId" element={<ObservabilityPage />} />
          <Route path="/deployments" element={<DeploymentsPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/inventory" element={<InventoryPage />} />
        </Route>

        {/* Fallback */}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </Router>
  );
}

export default App;
