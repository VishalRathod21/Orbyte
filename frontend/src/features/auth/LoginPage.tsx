/**
 * A1 Login (screen-specifications.md). POST /v1/auth/login through the coordinator (session lock).
 * After success PublicOnly redirects to `?next=` (safe in-app paths only) or the workspace.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { ChevronRight, Eye, EyeOff } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { Link, useSearchParams } from "react-router";
import { errorMessage, isApiError } from "@/api/errors";
import { useRuntime } from "@/auth/RuntimeContext";
import { CenteredCard } from "@/components/CenteredCard";
import { Button } from "@/components/ui/button";
import { Field, Input } from "@/components/ui/input";
import { isPublicDemo, PUBLIC_DEMO_ENTRY } from "@/lib/publicDemo";
import { safeNext } from "@/lib/safeRedirect";
import { FormError } from "./FormError";
import { loginSchema, type LoginValues } from "./schemas";
import { useRetryCountdown } from "./useRetryCountdown";

export function LoginPage() {
  const { coordinator } = useRuntime();
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
  const [showPassword, setShowPassword] = useState(false);
  const [showWorkspace, setShowWorkspace] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [retryLeft, startRetry] = useRetryCountdown();
  const [succeeded, setSucceeded] = useState(false);

  const form = useForm<LoginValues>({
    resolver: zodResolver(loginSchema),
    defaultValues: { email: "", password: "", tenant_slug: "" },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    const parsed = loginSchema.parse(values);
    try {
      await coordinator.login({
        email: parsed.email,
        password: parsed.password,
        ...(parsed.tenant_slug ? { tenant_slug: parsed.tenant_slug } : {}),
      });
      setSucceeded(true); // PublicOnly navigates once the session and /v1/me are ready
    } catch (error) {
      if (isApiError(error) && error.status === 429) startRetry(error.retryAfter ?? 30);
      setFormError(errorMessage(error, "login"));
      form.setValue("password", "");
      form.setFocus("password");
    }
  });

  const signupHref = next ? `/signup?next=${encodeURIComponent(next)}` : "/signup";
  const busy = isSubmitting || succeeded;

  // The public demo has no accounts to sign in to: its edge refuses sign-in. Say so, and point
  // to the entry page instead of showing a form that cannot work.
  if (isPublicDemo()) {
    return (
      <CenteredCard title="This is the public demo">
        <p className="text-body text-fg-muted">
          Sign-in is switched off here. The demo gives every visitor a temporary read-only account,
          with no e-mail address and no password.
        </p>
        <a
          href={PUBLIC_DEMO_ENTRY}
          className="mt-4 inline-flex items-center gap-1 font-medium text-accent hover:underline"
        >
          Try the read-only demo
          <ChevronRight className="size-4" aria-hidden="true" />
        </a>
      </CenteredCard>
    );
  }

  return (
    <CenteredCard title="Sign in to your workspace">
      <form noValidate onSubmit={onSubmit} className="flex flex-col gap-4">
        <Field id="login-email" label="Email" error={errors.email?.message}>
          {(a11y) => (
            <Input {...a11y} type="email" autoComplete="username" {...form.register("email")} />
          )}
        </Field>
        <Field
          id="login-password"
          label="Password"
          error={errors.password?.message}
          aside={
            <button
              type="button"
              onClick={() => setShowPassword((v) => !v)}
              className="inline-flex items-center gap-1 rounded text-small text-fg-muted hover:text-fg"
              aria-controls="login-password"
              aria-pressed={showPassword}
            >
              {showPassword ? (
                <EyeOff className="size-3.5" aria-hidden="true" />
              ) : (
                <Eye className="size-3.5" aria-hidden="true" />
              )}
              {showPassword ? "Hide" : "Show"}
            </button>
          }
        >
          {(a11y) => (
            <Input
              {...a11y}
              type={showPassword ? "text" : "password"}
              autoComplete="current-password"
              {...form.register("password")}
            />
          )}
        </Field>
        <div>
          <button
            type="button"
            onClick={() => setShowWorkspace((v) => !v)}
            aria-expanded={showWorkspace}
            aria-controls="login-workspace-region"
            className="inline-flex items-center gap-1 rounded text-small text-fg-muted hover:text-fg"
          >
            <ChevronRight
              className={showWorkspace ? "size-3.5 rotate-90" : "size-3.5"}
              aria-hidden="true"
            />
            Signing in to a specific workspace?
          </button>
          <div id="login-workspace-region" hidden={!showWorkspace} className="mt-3">
            <Field
              id="login-workspace"
              label="Workspace"
              error={errors.tenant_slug?.message}
              hint="The name in your workspace URL, for example acme-ops."
            >
              {(a11y) => (
                <Input
                  {...a11y}
                  autoComplete="off"
                  spellCheck={false}
                  {...form.register("tenant_slug")}
                />
              )}
            </Field>
          </div>
        </div>
        <FormError
          message={
            retryLeft > 0 ? `Too many attempts. Try again in ${retryLeft} seconds.` : formError
          }
        />
        <Button
          type="submit"
          variant="primary"
          size="lg"
          className="w-full"
          loading={busy}
          disabled={retryLeft > 0}
        >
          Sign in
        </Button>
        <div className="flex items-center justify-between text-small">
          <Link to="/forgot-password" className="rounded text-fg-muted hover:text-fg">
            Forgot password?
          </Link>
          <Link to={signupHref} className="rounded text-fg-muted hover:text-fg">
            Create account
          </Link>
        </div>
      </form>
    </CenteredCard>
  );
}
