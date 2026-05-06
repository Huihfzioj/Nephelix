import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import Layout from './components/layout/Layout';
import LandingPage from './pages/LandingPage';
import AuthPage from './pages/AuthPage';
import DashboardPage from './pages/DashboardPage';
import MyPoliciesPage from './pages/MyPoliciesPage';
import PolicyGenerationPage from './pages/PolicyGenerationPage';
import NewDeploymentPage from './pages/NewDeploymentPage';
import PipelineStatusPage from './pages/PipelineStatusPage';
import AuditReportPage from './pages/AuditReportPage';
import IaCViewerPage from './pages/IaCViewerPage';
import CostDashboardPage from './pages/CostDashboardPage';
import PoolsPage from './pages/PoolsPage';
import TTLPoliciesPage from './pages/TTLPoliciesPage';
import AnomalyFeedPage from './pages/AnomalyFeedPage';
import OptimizationActionsPage from './pages/OptimizationActionsPage';
import ActivityLogPage from './pages/ActivityLogPage';
import ObservabilityPage from './pages/ObservabilityPage';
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
          <Route path="/pipeline/:runId" element={<PipelineStatusPage />} />
          <Route path="/audit/:runId" element={<AuditReportPage />} />
          <Route path="/iac/:runId" element={<IaCViewerPage />} />
          <Route path="/costs" element={<CostDashboardPage />} />
          <Route path="/pools" element={<PoolsPage />} />
          <Route path="/ttl" element={<TTLPoliciesPage />} />
          <Route path="/anomalies" element={<AnomalyFeedPage />} />
          <Route path="/optimization" element={<OptimizationActionsPage />} />
          <Route path="/activity" element={<ActivityLogPage />} />
          <Route path="/observability/:runId" element={<ObservabilityPage />} />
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
