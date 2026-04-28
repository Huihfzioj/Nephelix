import { useState, useEffect } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { login, register, saveToken, saveUser, DEMO_CREDENTIALS } from '../store/authStore';
import '../styles/AuthPage.css';

// VITE_API_URL is already the full base (e.g. http://localhost:8000/api/v1)
const API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

async function backendAuth(
  path: string,
  body: object,
): Promise<{ access_token: string; user: { email: string; name: string; role: 'user' | 'admin' } } | null> {
  try {
    const res = await fetch(`${API_BASE}/auth/${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail ?? `HTTP ${res.status}`);
    }
    return res.json();
  } catch (e) {
    if (e instanceof TypeError) return null; // network / CORS — backend unavailable
    throw e;
  }
}

type AuthTabType = 'login' | 'register';

export default function AuthPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [activeTab, setActiveTab] = useState<AuthTabType>('login');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>('');

  // Login form state
  const [loginData, setLoginData] = useState({ email: '', password: '' });

  // Register form state
  const [registerData, setRegisterData] = useState({
    name: '',
    email: '',
    password: '',
    confirmPassword: '',
  });

  useEffect(() => {
    const tab = searchParams.get('tab') as AuthTabType;
    if (tab === 'login' || tab === 'register') setActiveTab(tab);
  }, [searchParams]);

  const handleLoginChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const { name, value } = e.target;
    setLoginData((prev) => ({ ...prev, [name]: value }));
    setError('');
  };

  const handleRegisterChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const { name, value } = e.target;
    setRegisterData((prev) => ({ ...prev, [name]: value }));
    setError('');
  };

  /** Fill the login form with a demo account with one click. */
  const fillDemo = (email: string, password: string) => {
    setLoginData({ email, password });
    setError('');
  };

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError('');
    try {
      const result = await backendAuth('login', loginData);
      if (result) {
        saveToken(result.access_token);
        saveUser(result.user);
      } else {
        // Backend unavailable — fall back to demo accounts
        login(loginData.email, loginData.password);
      }
      navigate('/dashboard');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Login failed');
      setLoading(false);
    }
  };

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');

    if (registerData.password !== registerData.confirmPassword) {
      setError('Passwords do not match');
      return;
    }
    if (registerData.password.length < 8) {
      setError('Password must be at least 8 characters');
      return;
    }

    setLoading(true);
    try {
      const result = await backendAuth('register', {
        email: registerData.email,
        password: registerData.password,
        name: registerData.name,
      });
      if (result) {
        saveToken(result.access_token);
        saveUser(result.user);
      } else {
        // Backend unavailable — fall back to demo registration
        register(registerData.name, registerData.email);
      }
      navigate('/dashboard');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Registration failed');
      setLoading(false);
    }
  };

  return (
    <div className="auth-page">
      <button onClick={() => navigate('/')} className="back-btn">
        ← Back
      </button>

      <div className="auth-container">
        <div className="auth-card">
          <div className="auth-header">
            <img
              src="/Logo.svg"
              alt="Nephelix Logo"
              style={{ display: 'block', margin: '0 auto 0.25rem', height: '80px' }}
            />
            <h1 style={{ marginTop: 0 }}>Nephelix</h1>
          </div>

          {/* ── Demo credentials hint ─────────────────────────────────── */}
          <div className="demo-accounts">
            <p className="demo-accounts__title">Default demo accounts</p>
            <div className="demo-accounts__grid">
              {DEMO_CREDENTIALS.map((cred) => (
                <button
                  key={cred.role}
                  type="button"
                  className={`demo-account-card demo-account-card--${cred.role}`}
                  onClick={() => {
                    setActiveTab('login');
                    fillDemo(cred.email, cred.password);
                  }}
                  title={`Sign in as ${cred.label}`}
                >
                  <span className="demo-account-card__badge">{cred.label}</span>
                  <span className="demo-account-card__email">{cred.email}</span>
                  <span className="demo-account-card__pwd">{cred.password}</span>
                </button>
              ))}
            </div>
          </div>

          {/* ── Tabs ─────────────────────────────────────────────────── */}
          <div className="auth-tabs">
            <button
              className={`tab ${activeTab === 'login' ? 'active' : ''}`}
              onClick={() => setActiveTab('login')}
            >
              Log In
            </button>
            <button
              className={`tab ${activeTab === 'register' ? 'active' : ''}`}
              onClick={() => setActiveTab('register')}
            >
              Sign Up
            </button>
          </div>

          {error && <div className="error-message">{error}</div>}

          {activeTab === 'login' ? (
            <form onSubmit={handleLogin} className="auth-form">
              <div className="form-group">
                <label htmlFor="login-email">Email</label>
                <div className="input-wrapper">
                  <input
                    id="login-email"
                    type="email"
                    name="email"
                    placeholder="your@email.com"
                    value={loginData.email}
                    onChange={handleLoginChange}
                    required
                  />
                </div>
              </div>

              <div className="form-group">
                <label htmlFor="login-password">Password</label>
                <div className="input-wrapper">
                  <input
                    id="login-password"
                    type="password"
                    name="password"
                    placeholder="••••••••"
                    value={loginData.password}
                    onChange={handleLoginChange}
                    required
                  />
                </div>
              </div>

              <button type="submit" className="submit-btn" disabled={loading}>
                {loading ? 'Logging in...' : 'Log In'}
              </button>

              <p className="auth-footer">
                Don't have an account?{' '}
                <button type="button" onClick={() => setActiveTab('register')} className="link-btn">
                  Sign up
                </button>
              </p>
            </form>
          ) : (
            <form onSubmit={handleRegister} className="auth-form">
              <div className="form-group">
                <label htmlFor="register-name">Full Name</label>
                <div className="input-wrapper">
                  <input
                    id="register-name"
                    type="text"
                    name="name"
                    placeholder="John Doe"
                    value={registerData.name}
                    onChange={handleRegisterChange}
                    required
                  />
                </div>
              </div>

              <div className="form-group">
                <label htmlFor="register-email">Email</label>
                <div className="input-wrapper">
                  <input
                    id="register-email"
                    type="email"
                    name="email"
                    placeholder="your@email.com"
                    value={registerData.email}
                    onChange={handleRegisterChange}
                    required
                  />
                </div>
              </div>

              <div className="form-group">
                <label htmlFor="register-password">Password</label>
                <div className="input-wrapper">
                  <input
                    id="register-password"
                    type="password"
                    name="password"
                    placeholder="••••••••"
                    value={registerData.password}
                    onChange={handleRegisterChange}
                    required
                  />
                </div>
              </div>

              <div className="form-group">
                <label htmlFor="register-confirm">Confirm Password</label>
                <div className="input-wrapper">
                  <input
                    id="register-confirm"
                    type="password"
                    name="confirmPassword"
                    placeholder="••••••••"
                    value={registerData.confirmPassword}
                    onChange={handleRegisterChange}
                    required
                  />
                </div>
              </div>

              <button type="submit" className="submit-btn" disabled={loading}>
                {loading ? 'Creating account...' : 'Sign Up'}
              </button>

              <p className="auth-footer">
                Already have an account?{' '}
                <button type="button" onClick={() => setActiveTab('login')} className="link-btn">
                  Log in
                </button>
              </p>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
