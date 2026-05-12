/**
 * Lightweight auth store backed by sessionStorage so the demo session
 * survives page refreshes but not browser-close.
 *
 * Default demo accounts:
 *   user  → user@nephelix.io   / user1234
 *   admin → admin@nephelix.io  / admin1234
 */

export type UserRole = 'user' | 'admin';

export interface AuthUser {
  email: string;
  name: string;
  role: UserRole;
}

const STORAGE_KEY = 'nephelix_auth_user';
const TOKEN_KEY   = 'nephelix_auth_token';

/** All recognised demo accounts (email → {name, role, password}) */
const DEMO_ACCOUNTS: Record<string, { name: string; role: UserRole; password: string }> = {
  'user@nephelix.io': { name: 'Demo User', role: 'user', password: 'user1234' },
  'admin@nephelix.io': { name: 'Admin User', role: 'admin', password: 'admin1234' },
};

// ── Read / Write helpers ──────────────────────────────────────────────────────

function loadUser(): AuthUser | null {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as AuthUser) : null;
  } catch {
    return null;
  }
}

export function saveUser(user: AuthUser): void {
  sessionStorage.setItem(STORAGE_KEY, JSON.stringify(user));
}

function clearUser(): void {
  sessionStorage.removeItem(STORAGE_KEY);
  sessionStorage.removeItem(TOKEN_KEY);
}

export function saveToken(token: string): void {
  sessionStorage.setItem(TOKEN_KEY, token);
}

export function getToken(): string | null {
  return sessionStorage.getItem(TOKEN_KEY);
}

// ── Public API ────────────────────────────────────────────────────────────────

/** Attempt login with email + password.  Returns the authenticated user or throws. */
export function login(email: string, password: string): AuthUser {
  const normalised = email.trim().toLowerCase();
  const account = DEMO_ACCOUNTS[normalised];
  if (!account || account.password !== password) {
    throw new Error('Invalid email or password');
  }
  const user: AuthUser = { email: normalised, name: account.name, role: account.role };
  saveUser(user);
  return user;
}

/** Persist a newly registered user as a standard 'user' role. */
export function register(name: string, email: string): AuthUser {
  const user: AuthUser = { email: email.trim().toLowerCase(), name, role: 'user' };
  saveUser(user);
  return user;
}

/** Retrieve the current session user (null if not logged in). */
export function getCurrentUser(): AuthUser | null {
  return loadUser();
}

/** Log out by clearing the stored session. */
export function logout(): void {
  clearUser();
}

/** True when a session is active. */
export function isAuthenticated(): boolean {
  return loadUser() !== null;
}

/** The two built-in demo accounts exposed for the UI hint panel. */
export const DEMO_CREDENTIALS = [
  { label: 'User', email: 'user@nephelix.io', password: 'user1234', role: 'user' as UserRole },
  { label: 'Admin', email: 'admin@nephelix.io', password: 'admin1234', role: 'admin' as UserRole },
];
