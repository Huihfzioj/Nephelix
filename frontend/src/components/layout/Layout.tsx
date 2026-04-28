import React, { useState } from 'react';
import { Outlet, useNavigate } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { Bell, Settings, User, Menu, LogOut } from 'lucide-react';
import { getCurrentUser, logout } from '../../store/authStore';

export const Layout: React.FC = () => {
  const [collapsed, setCollapsed] = useState(false);
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const navigate = useNavigate();
  const user = getCurrentUser();

  const handleLogout = () => {
    logout();
    navigate('/auth');
  };

  return (
    <div className="min-h-screen bg-gray-50">
      {/* ── Collapsible sidebar ─────────────────────────────────────── */}
      <Sidebar collapsed={collapsed} onToggle={() => setCollapsed((c) => !c)} />

      {/* ── Right-hand content column ───────────────────────────────── */}
      <div className={`transition-all duration-300 ${collapsed ? 'ml-16' : 'ml-60'}`}>

        {/* ── Sticky top header ─────────────────────────────────────── */}
        <header className="sticky top-0 z-30 h-16 flex items-center justify-between
          px-6 border-b border-gray-100 bg-white/80 backdrop-blur-md shadow-sm">

          {/* Left — mobile menu toggle + brand */}
          <div className="flex items-center gap-3">
            {/* Mobile hamburger (visible only when sidebar is collapsed on small screens) */}
            <button
              id="mobile-menu-toggle"
              onClick={() => setCollapsed((c) => !c)}
              aria-label="Toggle menu"
              className="lg:hidden p-2 rounded-lg text-gray-500 hover:bg-gray-100
                hover:text-gray-900 transition-colors focus:outline-none focus:ring-2
                focus:ring-primary-400"
            >
              <Menu className="w-5 h-5" />
            </button>

            <div className="flex items-center gap-2">
              <span className="text-base font-semibold text-gray-900">Nephelix Platform</span>
            </div>
          </div>

          {/* Right — actions + user avatar */}
          <div className="flex items-center gap-1">
            <button
              id="header-notifications"
              aria-label="Notifications"
              className="p-2 rounded-lg text-gray-400 hover:bg-gray-100 hover:text-gray-700
                transition-colors focus:outline-none focus:ring-2 focus:ring-primary-400"
            >
              <Bell className="w-5 h-5" />
            </button>

            <button
              id="header-settings"
              aria-label="Settings"
              onClick={() => navigate('/settings')}
              className="p-2 rounded-lg text-gray-400 hover:bg-gray-100 hover:text-gray-700
                transition-colors focus:outline-none focus:ring-2 focus:ring-primary-400"
            >
              <Settings className="w-5 h-5" />
            </button>

            {/* User avatar / menu */}
            <div className="relative ml-1">
              <button
                id="header-user-menu"
                onClick={() => setUserMenuOpen((o) => !o)}
                aria-label="User menu"
                className="flex items-center gap-2 px-2 py-1.5 rounded-lg
                  hover:bg-gray-100 transition-colors focus:outline-none
                  focus:ring-2 focus:ring-primary-400"
              >
                <div className="w-8 h-8 rounded-full bg-primary-100 flex items-center
                  justify-center flex-shrink-0">
                  <User className="w-4 h-4 text-primary-600" />
                </div>
                {user && (
                  <span className="hidden sm:block text-sm font-medium text-gray-700 max-w-[120px] truncate">
                    {user.name}
                  </span>
                )}
              </button>

              {/* Dropdown */}
              {userMenuOpen && (
                <>
                  {/* Backdrop */}
                  <div
                    className="fixed inset-0 z-10"
                    onClick={() => setUserMenuOpen(false)}
                  />
                  <div className="absolute right-0 top-full mt-2 w-52 bg-white rounded-xl
                    shadow-lg border border-gray-100 py-1.5 z-20 animate-fadeIn">
                    {user && (
                      <div className="px-4 py-2 border-b border-gray-100">
                        <p className="text-sm font-semibold text-gray-900 truncate">{user.name}</p>
                        <p className="text-xs text-gray-400 truncate">{user.email}</p>
                        <span className={`mt-1 inline-block text-xs font-bold px-2 py-0.5 rounded
                          ${user.role === 'admin'
                            ? 'bg-purple-100 text-purple-700'
                            : 'bg-primary-100 text-primary-700'}`}>
                          {user.role.toUpperCase()}
                        </span>
                      </div>
                    )}
                    <button
                      id="logout-btn"
                      onClick={handleLogout}
                      className="w-full flex items-center gap-2 px-4 py-2.5 text-sm
                        text-danger-600 hover:bg-danger-50 transition-colors"
                    >
                      <LogOut className="w-4 h-4" />
                      Sign out
                    </button>
                  </div>
                </>
              )}
            </div>
          </div>
        </header>

        {/* ── Page content ─────────────────────────────────────────── */}
        <main className="p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
};

export default Layout;
