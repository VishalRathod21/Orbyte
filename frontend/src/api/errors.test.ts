import { describe, expect, it } from "vitest";
import { ApiError, errorFromResponse, errorMessage, parseRetryAfter, policyDetail } from "./errors";

function problem(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/problem+json", "x-request-id": "req-123", ...headers },
  });
}

describe("errorFromResponse", () => {
  it("parses problem+json with a code, request id and Retry-After", async () => {
    const err = await errorFromResponse(
      problem(
        429,
        { title: "Too Many Requests", status: 429, detail: "x", code: "quality_quota_exceeded" },
        { "retry-after": "17" },
      ),
    );
    expect(err).toMatchObject({
      kind: "http",
      status: 429,
      code: "quality_quota_exceeded",
      requestId: "req-123",
      retryAfter: 17,
    });
  });

  it("maps the backend's 422 problem+json errors[] onto field errors", async () => {
    const err = await errorFromResponse(
      problem(422, {
        type: "about:blank",
        title: "Unprocessable Entity",
        status: 422,
        detail: "Request validation failed",
        errors: [
          {
            loc: ["body", "email"],
            msg: "value is not a valid email address",
            type: "value_error",
          },
        ],
      }),
    );
    expect(err.fieldErrors).toEqual({ email: "value is not a valid email address" });
    expect(policyDetail(err)).toBeUndefined(); // never shown as a policy message
  });

  it("also accepts FastAPI's default 422 detail[] (as the OpenAPI document declares)", async () => {
    const err = await errorFromResponse(
      problem(422, {
        detail: [
          { loc: ["body", "email"], msg: "value is not a valid email", type: "value_error" },
          { loc: ["body", "email"], msg: "second", type: "x" },
          { loc: ["body", "organization_slug"], msg: "String should match pattern", type: "x" },
        ],
      }),
    );
    expect(err.fieldErrors).toEqual({
      email: "value is not a valid email",
      organization_slug: "String should match pattern",
    });
  });

  it("survives a non-JSON error page from a proxy", async () => {
    const err = await errorFromResponse(
      new Response("<html>Bad gateway</html>", { status: 502, statusText: "Bad Gateway" }),
    );
    expect(err).toMatchObject({ kind: "http", status: 502, title: "Bad Gateway" });
  });
});

describe("errorMessage", () => {
  const http = (status: number, extra: Partial<ConstructorParameters<typeof ApiError>[0]> = {}) =>
    new ApiError({ kind: "http", status, ...extra });

  it("prefers the backend code, then the status", () => {
    expect(errorMessage(http(403, { code: "quality_models_not_enabled" }))).toMatch(
      /Quality model isn't enabled/,
    );
    expect(errorMessage(http(403))).toBe("You don't have access to this.");
  });

  it("covers 401, 403, 404, 409, 422, 429 and 5xx", () => {
    expect(errorMessage(http(401), "login")).toBe("Email or password is incorrect.");
    expect(errorMessage(http(401))).toMatch(/session ended/i);
    expect(errorMessage(http(404))).toBe("Not found.");
    expect(errorMessage(http(404), "signup")).toMatch(/Registration is closed/);
    expect(errorMessage(http(409))).toMatch(/changed/);
    expect(errorMessage(http(422))).toBe("Some fields need attention.");
    expect(errorMessage(http(429, { retryAfter: 12 }))).toBe(
      "Too many attempts. Try again in 12 seconds.",
    );
    expect(errorMessage(http(503), "login")).toBe("Sign-in is temporarily unavailable.");
    expect(errorMessage(http(500))).toMatch(/having trouble/);
  });

  it("never echoes server detail text", () => {
    const err = http(500, { detail: "Traceback (most recent call last): secret_table" });
    expect(errorMessage(err)).not.toContain("secret_table");
  });

  it("names network, aborted, stale and session-ended failures", () => {
    expect(errorMessage(new ApiError({ kind: "network" }))).toMatch(/Can't reach Orbyte/);
    expect(errorMessage(new ApiError({ kind: "aborted" }))).toMatch(/cancelled/);
    expect(errorMessage(new ApiError({ kind: "stale" }))).toMatch(/workspace changed/);
    expect(errorMessage(new ApiError({ kind: "session-ended" }))).toMatch(/Sign in again/);
    expect(errorMessage(new Error("boom"))).toBe("Something went wrong. Try again.");
  });

  it("shows identity policy text only for 422 string details", () => {
    expect(policyDetail(http(422, { detail: "password must be at least 12 characters" }))).toBe(
      "Password must be at least 12 characters",
    );
    expect(policyDetail(http(400, { detail: "x" }))).toBeUndefined();
  });

  it("parses Retry-After seconds only", () => {
    expect(parseRetryAfter("5")).toBe(5);
    expect(parseRetryAfter("2.2")).toBe(3);
    expect(parseRetryAfter("Wed, 21 Oct 2015 07:28:00 GMT")).toBeUndefined();
    expect(parseRetryAfter(null)).toBeUndefined();
  });
});
