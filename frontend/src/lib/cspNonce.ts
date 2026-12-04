/**
 * Style nonce for the production Content-Security-Policy (style-src 'self' 'nonce-…').
 *
 * One dependency creates a <style> element at run time: the scroll lock behind Radix dialogs
 * (react-remove-scroll, through react-style-singleton). The web server puts a fresh random
 * nonce into every HTML response: in the CSP header and in index.html's
 * <meta property="csp-nonce" nonce="…"> (deploy/web). Handing that nonce to the library lets
 * exactly that element through; the policy needs no 'unsafe-inline'.
 *
 * Without a server-set nonce (the Vite dev server, tests) the placeholder is still in place and
 * nothing is configured: there is no CSP to satisfy.
 */
import { setNonce } from "get-nonce";

export const NONCE_PLACEHOLDER = "__NEXUS_CSP_NONCE__";

export function readCspNonce(doc: Document = document): string | null {
  const meta = doc.querySelector<HTMLMetaElement>('meta[property="csp-nonce"]');
  // Browsers hide the attribute's value from scripts and expose it as the `nonce` property.
  const nonce = meta?.nonce || meta?.getAttribute("nonce") || "";
  return /^[A-Za-z0-9+/_=-]{16,}$/.test(nonce) && nonce !== NONCE_PLACEHOLDER ? nonce : null;
}

export function applyCspNonce(doc: Document = document): boolean {
  const nonce = readCspNonce(doc);
  if (nonce) setNonce(nonce);
  return nonce !== null;
}
