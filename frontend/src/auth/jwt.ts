/**
 * Reads routing claims from the access token. This is NOT verification: the backend verifies
 * every token on every request. The client only needs `sid` (session) and `tid` (workspace) to
 * notice that another tab replaced the session (switch, login), so it never mixes workspaces.
 */
export interface AccessClaims {
  sub: string;
  tid: string;
  sid: string;
  exp: number;
}

function base64UrlDecode(segment: string): string {
  const padded = segment
    .replace(/-/g, "+")
    .replace(/_/g, "/")
    .padEnd(Math.ceil(segment.length / 4) * 4, "=");
  const binary = atob(padded);
  const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

export function readAccessClaims(token: string): AccessClaims | null {
  const parts = token.split(".");
  if (parts.length !== 3 || !parts[1]) return null;
  try {
    const payload = JSON.parse(base64UrlDecode(parts[1])) as Record<string, unknown>;
    const { sub, tid, sid, exp } = payload;
    if (typeof sub !== "string" || typeof tid !== "string" || typeof sid !== "string") return null;
    return { sub, tid, sid, exp: typeof exp === "number" ? exp : 0 };
  } catch {
    return null;
  }
}
