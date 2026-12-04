import { describe, expect, it } from "vitest";
import { safeNext, slugOf } from "./safeRedirect";

describe("safeNext", () => {
  it.each([
    "/w/acme",
    "/w/acme/knowledge",
    "/w/acme-ops/settings/members",
    "/w/acme/activity?outcome=denied",
  ])("accepts in-app workspace path %s", (path) => expect(safeNext(path)).toBe(path));

  it.each([
    "https://evil.example/w/acme",
    "//evil.example/w/acme",
    "/\\evil.example",
    "/w/acme\\..\\..",
    "/w//evil.example",
    "/w/acme/%2F%2Fevil",
    "/w/acme/%5cevil",
    "/login",
    "/",
    "javascript:alert(1)",
    "/w/ACME",
    "/w/acme\n/x",
    "",
    null,
    `/w/acme/${"a".repeat(600)}`,
  ])("rejects %s", (path) => expect(safeNext(path)).toBeNull());

  it("extracts the slug", () => {
    expect(slugOf("/w/acme/knowledge")).toBe("acme");
  });
});
