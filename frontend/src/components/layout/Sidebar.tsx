import React from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import {
  LayoutDashboard,
  GitBranch,
  Shield,
  Eye,
  DollarSign,
  Layers,
  Clock,
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  Plus,
  ScrollText,
} from 'lucide-react';

const NAV_ITEMS = [
  { title: 'Dashboard',     url: '/dashboard',       icon: LayoutDashboard },
  { title: 'New Pipeline',  url: '/new-deployment',  icon: Plus            },
  { title: 'My Policies',   url: '/policies',        icon: ScrollText      },
  { title: 'Pipelines',     url: '/pipeline',        icon: GitBranch       },
  { title: 'Security',      url: '/audit',           icon: Shield          },
  { title: 'Observability', url: '/observability',   icon: Eye             },
  { title: 'Cost Dashboard',url: '/costs',           icon: DollarSign      },
  { title: 'Cost Pools',    url: '/pools',           icon: Layers          },
  { title: 'TTL Policies',  url: '/ttl',             icon: Clock           },
  { title: 'Bookings',      url: '/bookings',        icon: CalendarDays    },
];

interface SidebarProps {
  collapsed: boolean;
  onToggle: () => void;
}

export const Sidebar: React.FC<SidebarProps> = ({ collapsed, onToggle }) => {
  const location = useLocation();

  return (
    <aside
      className={`fixed left-0 top-0 h-screen flex flex-col z-40 transition-all duration-300
        border-r border-white/5 shadow-xl
        ${collapsed ? 'w-16' : 'w-60'}`}
      style={{ background: '#0f2133' }}
    >
      {/* ── Logo area ──────────────────────────────────────────────── */}
      <div
        className={`flex items-center h-16 border-b border-white/10 flex-shrink-0
          ${collapsed ? 'justify-center px-0' : 'gap-3 px-4'}`}
      >
        <img
          src="/Logo.svg"
          alt="Nephelix"
          className="w-8 h-8 flex-shrink-0 object-contain"
        />
        {!collapsed && (
          <span className="text-lg font-bold text-white tracking-tight">
            Nephelix
          </span>
        )}
      </div>

      {/* ── Navigation ─────────────────────────────────────────────── */}
      <nav className="flex-1 py-4 overflow-y-auto">
        <ul className="space-y-1 px-2">
          {NAV_ITEMS.map((item) => {
            // Match exactly for dashboard and new-deployment; prefix match for others
            const isActive =
              item.url === '/dashboard' || item.url === '/new-deployment'
                ? location.pathname === item.url
                : location.pathname.startsWith(item.url);

            return (
              <li key={item.url}>
                <NavLink
                  to={item.url}
                  title={collapsed ? item.title : undefined}
                  className={`flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm
                    transition-all font-medium focus:outline-none
                    focus:ring-2 focus:ring-primary-400 focus:ring-offset-1
                    ${
                      isActive
                        ? 'bg-primary-600 text-white shadow-md shadow-primary-500/30'
                        : 'text-white/60 hover:bg-white/10 hover:text-white'
                    }`}
                >
                  <item.icon className="w-5 h-5 flex-shrink-0" />
                  {!collapsed && <span>{item.title}</span>}
                </NavLink>
              </li>
            );
          })}
        </ul>
      </nav>

      {/* ── Collapse toggle ─────────────────────────────────────────── */}
      <button
        id="sidebar-toggle"
        onClick={onToggle}
        aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
        className="flex items-center justify-center h-12 border-t border-white/10
          text-white/30 hover:text-white hover:bg-white/10 transition-colors"
      >
        {collapsed
          ? <ChevronRight className="w-4 h-4" />
          : <ChevronLeft  className="w-4 h-4" />}
      </button>
    </aside>
  );
};

export default Sidebar;
