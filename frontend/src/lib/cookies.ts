/**
 * The CSRF cookie is JavaScript-readable by design (double submit, bound to the session by an
 * HMAC on the server). The refresh cookie is HttpOnly and never visible here.
 *
 * Production (Secure) uses `__Host-nexus_csrf`; development without TLS uses `nexus_csrf`.
 */
const CSRF_COOKIE_NAMES = ["__Host-nexus_csrf", "nexus_csrf"] as const;

export function readCookie(cookieString: string, name: string): string | null {
  for (const part of cookieString.split(";")) {
    const index = part.indexOf("=");
    if (index < 0) continue;
    if (part.slice(0, index).trim() === name) {
      const value = part.slice(index + 1).trim();
      try {
        return decodeURIComponent(value);
      } catch {
        return value;
      }
    }
  }
  return null;
}

export function readCsrfCookie(cookieString: string = document.cookie): string | null {
  for (const name of CSRF_COOKIE_NAMES) {
    const value = readCookie(cookieString, name);
    if (value) return value;
  }
  return null;
}
