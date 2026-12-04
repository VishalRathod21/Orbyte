import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { RuntimeProvider } from "@/auth/RuntimeContext";
import type { SessionRuntime } from "@/auth/runtime";
import { ToastProvider } from "@/components/ui/toast";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ThemeProvider } from "@/lib/theme";

/** Everything above the router. SessionProvider lives inside the router (it navigates). */
export function Providers({ runtime, children }: { runtime: SessionRuntime; children: ReactNode }) {
  return (
    <RuntimeProvider runtime={runtime}>
      <QueryClientProvider client={runtime.queryClient}>
        <ThemeProvider>
          <TooltipProvider delayDuration={400}>
            <ToastProvider>{children}</ToastProvider>
          </TooltipProvider>
        </ThemeProvider>
      </QueryClientProvider>
    </RuntimeProvider>
  );
}
