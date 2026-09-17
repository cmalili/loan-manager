"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Banknote,
  CalendarDays,
  ChevronRight,
  Landmark,
  LayoutDashboard,
  LogOut,
  Menu,
  Receipt,
  Users,
  X
} from "lucide-react";

import { useAuth } from "@/components/AuthProvider";
import { formatDate, todayIsoDate } from "@/lib/format";

const navigation = [
  { href: "/dashboard", label: "Dashboard", icon: LayoutDashboard },
  { href: "/borrowers", label: "Borrowers", icon: Users },
  { href: "/loans", label: "Loans", icon: Banknote },
  { href: "/payments", label: "Payments", icon: Receipt },
  { href: "/overdue", label: "Overdue", icon: AlertTriangle }
];

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { user, logout } = useAuth();
  const [isMenuOpen, setIsMenuOpen] = useState(false);
  const activeItem = navigation.find((item) => item.href === pathname) ?? navigation[0];

  useEffect(() => {
    setIsMenuOpen(false);
  }, [pathname]);

  function handleLogout() {
    logout();
    router.replace("/login");
  }

  return (
    <div className={isMenuOpen ? "app-shell menu-open" : "app-shell"}>
      <button
        aria-label="Close navigation"
        className="sidebar-scrim"
        onClick={() => setIsMenuOpen(false)}
        type="button"
      />
      <aside className="sidebar" aria-label="Application navigation">
        <div className="brand-block">
          <div className="brand-mark" aria-hidden="true">
            <Landmark size={20} strokeWidth={2.2} />
          </div>
          <div>
            <p className="brand-title">Loan Manager</p>
            <p className="brand-subtitle">Internal operations</p>
          </div>
          <button
            aria-label="Close navigation"
            className="sidebar-close"
            onClick={() => setIsMenuOpen(false)}
            type="button"
          >
            <X size={19} />
          </button>
        </div>

        <p className="nav-label">Workspace</p>
        <nav className="sidebar-nav" aria-label="Primary">
          {navigation.map((item) => {
            const Icon = item.icon;
            const isActive = pathname === item.href;
            return (
              <Link
                aria-current={isActive ? "page" : undefined}
                className={isActive ? "nav-item active" : "nav-item"}
                href={item.href}
                key={item.href}
              >
                <Icon aria-hidden="true" size={18} />
                <span>{item.label}</span>
                <ChevronRight className="nav-chevron" aria-hidden="true" size={15} />
              </Link>
            );
          })}
        </nav>

        <div className="sidebar-footer">
          <div>
            <p className="user-name">{user?.full_name ?? "Signed in"}</p>
            <p className="user-role">{user?.role ?? "user"}</p>
          </div>
          <button
            aria-label="Sign out"
            className="icon-button"
            onClick={handleLogout}
            title="Sign out"
            type="button"
          >
            <LogOut aria-hidden="true" size={18} />
          </button>
        </div>
      </aside>

      <main className="main-surface">
        <header className="topbar" aria-label="Workspace controls">
          <div className="workspace-title">
            <button
              aria-expanded={isMenuOpen}
              aria-label="Open navigation"
              className="menu-button"
              onClick={() => setIsMenuOpen(true)}
              type="button"
            >
              <Menu aria-hidden="true" size={20} />
            </button>
            <div>
              <span>Workspace</span>
              <strong>{activeItem.label}</strong>
            </div>
          </div>

          <div className="topbar-meta">
            <div className="business-date">
              <CalendarDays aria-hidden="true" size={16} />
              <span>{formatDate(todayIsoDate())}</span>
            </div>
          </div>
        </header>

        {children}
      </main>
    </div>
  );
}
