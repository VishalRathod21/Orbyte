import { describe, expect, it } from "vitest";
import { NONCE_PLACEHOLDER, readCspNonce } from "./cspNonce";

function docWith(nonce: string | null): Document {
  const doc = document.implementation.createHTMLDocument("t");
  if (nonce !== null) {
    const meta = doc.createElement("meta");
    meta.setAttribute("property", "csp-nonce");
    meta.setAttribute("nonce", nonce);
    doc.head.append(meta);
  }
  return doc;
}

describe("CSP style nonce", () => {
  it("reads the nonce the web server put into index.html", () => {
    expect(readCspNonce(docWith("9f2c1e7a4b6d8f0a1c3e5a7b9d1f2e4c"))).toBe(
      "9f2c1e7a4b6d8f0a1c3e5a7b9d1f2e4c",
    );
  });

  it("ignores the unreplaced placeholder (dev server, tests), a missing tag and junk", () => {
    expect(readCspNonce(docWith(NONCE_PLACEHOLDER))).toBeNull();
    expect(readCspNonce(docWith(null))).toBeNull();
    expect(readCspNonce(docWith(""))).toBeNull();
    expect(readCspNonce(docWith("short"))).toBeNull();
    expect(readCspNonce(docWith("abc' 'unsafe-inline' x"))).toBeNull();
  });
});
