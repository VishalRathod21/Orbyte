import { render, screen } from "@testing-library/react";
import { lazy, Suspense } from "react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { isChunkLoadError, RouteErrorBoundary } from "./errors/SystemPages";
import { PageFallback } from "./shell/PageFallback";

describe("lazily loaded pages", () => {
  it("recognises each browser's failed-chunk error and nothing else", () => {
    for (const message of [
      "Failed to fetch dynamically imported module: https://nexus.example.com/assets/AskPage-abc.js",
      "error loading dynamically imported module",
      "Importing a module script failed.",
      "Unable to preload CSS for /assets/index-abc.css",
    ]) {
      expect(isChunkLoadError(new TypeError(message))).toBe(true);
    }
    expect(isChunkLoadError(new Error("Cannot read properties of undefined"))).toBe(false);
    expect(isChunkLoadError("Failed to fetch dynamically imported module")).toBe(false);
    expect(isChunkLoadError(null)).toBe(false);
  });

  it("offers a reload when a page's code can't be downloaded, without leaking the URL", async () => {
    const quiet = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const Broken = lazy(() =>
      Promise.reject(
        new TypeError(
          "Failed to fetch dynamically imported module: https://nexus.example.com/assets/AskPage-abc.js",
        ),
      ),
    );
    const router = createMemoryRouter(
      [
        {
          path: "/",
          errorElement: <RouteErrorBoundary />,
          element: (
            <Suspense fallback={<PageFallback />}>
              <Broken />
            </Suspense>
          ),
        },
      ],
      { initialEntries: ["/"] },
    );
    render(<RouterProvider router={router} />);
    expect(await screen.findByRole("heading", { name: "Reload to continue" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("AskPage-abc.js");
    quiet.mockRestore();
  });

  it("announces loading and reserves the page's space while code loads", () => {
    const { container } = render(<PageFallback label="Loading settings" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading settings");
    expect(container.firstElementChild).toHaveClass("min-h-[60vh]");
  });
});
