/**
 * UI preferences in localStorage (frontend-architecture.md, State strategy): non-sensitive
 * settings only, never tokens, ids or content. Every access tolerates unavailable storage.
 */
export function readPreference(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writePreference(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // ignore: preferences are a convenience
  }
}

export const SIDEBAR_COLLAPSED_KEY = "nexus.sidebar.collapsed";
