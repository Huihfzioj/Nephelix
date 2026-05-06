import React, { useEffect, useRef, useState } from 'react';
import { Outlet, useNavigate } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { Bell, Settings, User, Menu, LogOut } from 'lucide-react';
import { getCurrentUser, logout } from '../../store/authStore';
import { listNotifications, type Notification } from '../../api/notificationsApi';

const SEVERITY_COLORS: Record<string, string> = {
  error:   'bg-red-50 border-red-200 text-red-800',
  warning: 'bg-yellow-50 border-yellow-200 text-yellow-800',
  info:    'bg-blue-50 border-blue-200 text-blue-800',
};

const SEVERITY_DOT: Record<string, string> = {
  error:   'bg-red-500',
  warning: 'bg-yellow-500',
  info:    'bg-blue-500',
};

function timeAgo(iso: string): string {
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  if (diff < 60)   return 'just now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

export const Layout: React.FC = () => {
  const [collapsed, setCollapsed] = useState(false);
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const [notifOpen, setNotifOpen] = useState(false);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unread, setUnread] = useState(0);
  const notifRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();
  const user = getCurrentUser();

  // Fetch notifications on mount and every 5 minutes
  useEffect(() => {
    const fetch = () => {
      listNotifications()
        .then(data => {
          setNotifications(data);
          setUnread(data.filter(n => n.severity !== 'info').length);
        })
        .catch(() => {});
    };
    fetch();
    const interval = setInterval(fetch, 300_000);
    return () => clearInterval(interval);
  }, []);

  // Close dropdown on outside click
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (notifRef.current && !notifRef.current.contains(e.target as Node)) {
        setNotifOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  const handleLogout = () => {
    logout();
    navigate('/auth');
  };

  const openNotif = () => {
    setNotifOpen(o => !o);
    setUnread(0);
    setUserMenuOpen(false);
  };

  return (
    <div className="min-h-screen bg-gray-50">
      <Sidebar collapsed={collapsed} onToggle={() => setCollapsed((c) => !c)} />

      <div className={`transition-all duration-300 ${collapsed ? 'ml-16' : 'ml-60'}`}>

        <header className="sticky top-0 z-30 h-16 flex items-center justify-between
          px-6 border-b border-gray-100 bg-white/80 backdrop-blur-md shadow-sm">

          {/* Left */}
          <div className="flex items-center gap-3">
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
            <span className="text-base font-semibold text-gray-900">Nephelix Platform</span>
          </div>

          {/* Right */}
          <div className="flex items-center gap-1">

            {/* Notifications bell */}
            <div ref={notifRef} className="relative">
              <button
                id="header-notifications"
                aria-label="Notifications"
                onClick={openNotif}
                className="relative p-2 rounded-lg text-gray-400 hover:bg-gray-100 hover:text-gray-700
                  transition-colors focus:outline-none focus:ring-2 focus:ring-primary-400"
              >
                <Bell className="w-5 h-5" />
                {unread > 0 && (
                  <span className="absolute top-1 right-1 w-4 h-4 flex items-center justify-center
                    bg-red-500 text-white text-[10px] font-bold rounded-full leading-none">
                    {unread > 9 ? '9+' : unread}
                  </span>
                )}
              </button>

              {/* Notifications dropdown */}
              {notifOpen && (
                <div className="absolute right-0 top-full mt-2 w-96 bg-white rounded-xl
                  shadow-xl border border-gray-100 z-50 overflow-hidden">
                  <div className="px-4 py-3 border-b border-gray-100 flex items-center justify-between">
                    <span className="text-sm font-semibold text-gray-900">Notifications</span>
                    {notifications.length > 0 && (
                      <span className="text-xs text-gray-400">{notifications.length} recent</span>
                    )}
                  </div>

                  <div className="max-h-96 overflow-y-auto divide-y divide-gray-50">
                    {notifications.length === 0 ? (
                      <p className="px-4 py-6 text-sm text-center text-gray-400">
                        No notifications in the last 7 days
                      </p>
                    ) : (
                      notifications.map(n => (
                        <div
                          key={n.id}
                          className={`px-4 py-3 flex gap-3 items-start border-l-2 ${SEVERITY_COLORS[n.severity]}`}
                        >
                          <span className={`mt-1.5 w-2 h-2 rounded-full flex-shrink-0 ${SEVERITY_DOT[n.severity]}`} />
                          <div className="flex-1 min-w-0">
                            <p className="text-sm font-medium truncate">{n.title}</p>
                            <p className="text-xs mt-0.5 opacity-80 line-clamp-2">{n.message}</p>
                          </div>
                          <span className="text-xs opacity-60 flex-shrink-0 mt-0.5">
                            {timeAgo(n.fired_at)}
                          </span>
                        </div>
                      ))
                    )}
                  </div>

                  {notifications.length > 0 && (
                    <div className="px-4 py-2 border-t border-gray-100 text-center">
                      <button
                        onClick={() => { navigate('/anomalies'); setNotifOpen(false); }}
                        className="text-xs text-indigo-600 hover:underline"
                      >
                        View all anomalies →
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>

            <button
              id="header-settings"
              aria-label="Settings"
              onClick={() => navigate('/settings')}
              className="p-2 rounded-lg text-gray-400 hover:bg-gray-100 hover:text-gray-700
                transition-colors focus:outline-none focus:ring-2 focus:ring-primary-400"
            >
              <Settings className="w-5 h-5" />
            </button>

            {/* User menu */}
            <div className="relative ml-1">
              <button
                id="header-user-menu"
                onClick={() => { setUserMenuOpen((o) => !o); setNotifOpen(false); }}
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

              {userMenuOpen && (
                <>
                  <div className="fixed inset-0 z-10" onClick={() => setUserMenuOpen(false)} />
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

        <main className="p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
};

export default Layout;
