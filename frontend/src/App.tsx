import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import Layout from './components/layout/Layout';
import DashboardPage from './pages/DashboardPage';
import NewDeploymentPage from './pages/NewDeploymentPage';
import PipelineStatusPage from './pages/PipelineStatusPage';
import AuditReportPage from './pages/AuditReportPage';
import IaCViewerPage from './pages/IaCViewerPage';
import CostDashboardPage from './pages/CostDashboardPage';
import ObservabilityPage from './pages/ObservabilityPage';
import './App.css';

function App() {
  return (
    <Router>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<DashboardPage />} />
          <Route path="/new-deployment" element={<NewDeploymentPage />} />
          <Route path="/pipeline/:runId" element={<PipelineStatusPage />} />
          <Route path="/audit/:runId" element={<AuditReportPage />} />
          <Route path="/iac/:runId" element={<IaCViewerPage />} />
          <Route path="/costs/:runId" element={<CostDashboardPage />} />
          <Route path="/observability/:runId" element={<ObservabilityPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </Router>
  );
}

export default App;
