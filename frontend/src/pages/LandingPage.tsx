import { useNavigate } from 'react-router-dom';
import '../styles/LandingPage.css';

export default function LandingPage() {
  const navigate = useNavigate();

  return (
    <div className="landing-page">
      {/* Header with Logo */}
      <header className="Header-Container">
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px', flexShrink: 0 }}>
          <img src="/src/assets/images/Logo.svg" alt="Helexia Logo" className="logo" style={{ display: 'block', lineHeight: 1 }} />
          <span style={{
            fontFamily: "'Satoshi', sans-serif",
            fontSize: 'clamp(0.95rem, 1.3vw, 1.15rem)',
            fontWeight: 600,
            color: 'rgba(25, 87, 114, 1)',
            whiteSpace: 'nowrap',
            lineHeight: 1.2
          }}>Nephelix</span>
        </div>
        <nav className="nav-section">
          <a href="#features">Features</a>
          <a href="#pricing">Pricing</a>
          <a href="#docs">Docs</a>
          <a href="#tutorials">Tutorials</a>
        </nav>
        <div className="nav-buttons">
          <button
            onClick={() => navigate('/auth?tab=login')}
            className="login-btn"
          >
            Log in
          </button>
          <button
            onClick={() => navigate('/auth?tab=register')}
            className="register-btn"
          >
            Register
          </button>
        </div>
      </header>

      {/* Hero Section */}
      <section className="hero">
        <h1 className="Heading">
          Infrastructure That Thinks.
          <span className="text-style-1">Built for Developers</span>
        </h1>
        <p className="subheading">
          Eliminate manual deployment,<br />
          reduce risks,<br />
          and keep your cloud costs under control—automatically.
        </p>
        <button
          onClick={() => navigate('/auth?tab=register')}
          className="Call-to-Action-Container"
        >
          <span className="Text">Get Started for Free</span>
        </button>
      </section>
    </div>
  );
}
