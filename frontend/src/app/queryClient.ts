import { QueryClient } from "@tanstack/react-query";
import { isApiError } from "@/api/errors";

const RETRYABLE_STATUS = new Set([502, 503, 504]);

/**
 * Queries retry only network errors and 502/503/504, at most twice, honouring Retry-After.
 * Mutations never retry (frontend-architecture.md: answers cost model time, quotas count requests).
 */
export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (failureCount >= 2 || !isApiError(error)) return false;
  return error.kind === "network" || (error.kind === "http" && RETRYABLE_STATUS.has(error.status));
}

export function retryDelay(failureCount: number, error: unknown): number {
  if (isApiError(error) && error.retryAfter !== undefined) {
    return Math.min(error.retryAfter, 30) * 1000;
  }
  return Math.min(1000 * 2 ** failureCount, 8000);
}

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: shouldRetryQuery,
        retryDelay,
        staleTime: 30_000,
        refetchOnWindowFocus: true,
      },
      mutations: { retry: false },
    },
  });
}
