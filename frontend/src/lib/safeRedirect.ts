/**
 * `?next=` targets are accepted only when they are same-origin in-app workspace paths. Anything
 * else (absolute URLs, protocol-relative `//host`, backslashes that some parsers treat as `/`,
 * control characters, encoded slashes) falls back to the default.
 */
const SAFE_NEXT =
  /^\/w\/[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])(?:\/[A-Za-z0-9._~\-/]*)?(?:\?[A-Za-z0-9._~\-=&%]*)?$/;

export function safeNext(raw: string | null | undefined): string | null {
  if (!raw || raw.length > 512) return null;
  if (raw.includes("\\") || raw.includes("//")) return null;
  for (let i = 0; i < raw.length; i += 1) {
    const code = raw.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return null; // control characters
  }
  if (/%2f|%5c/i.test(raw)) return null;
  return SAFE_NEXT.test(raw) ? raw : null;
}

/** Slug of a safe next path, used to tell whether it targets the current workspace. */
export function slugOf(path: string): string | null {
  const match = /^\/w\/([^/?]+)/.exec(path);
  return match?.[1] ?? null;
}
