/**
 * A2 Register (screen-specifications.md). Signup is OFF by default on the backend and there is no
 * public configuration endpoint (BD-6), so the page is always reachable and a 404 switches it to
 * "Registration is closed".
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { DoorClosed } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { Link } from "react-router";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import { useRuntime } from "@/auth/RuntimeContext";
import { CenteredCard } from "@/components/CenteredCard";
import { Button, buttonVariants } from "@/components/ui/button";
import { Field, Input } from "@/components/ui/input";
import { FormError } from "./FormError";
import { PASSWORD_MAX, PASSWORD_MIN, signupSchema, slugify, type SignupValues } from "./schemas";
import { useRetryCountdown } from "./useRetryCountdown";

const FIELD_COPY: Record<string, string> = {
  email: "Enter a valid email address.",
  password: `Use ${PASSWORD_MIN}–${PASSWORD_MAX} characters.`,
  full_name: "Use at most 200 characters.",
  organization_name: "Enter your organization's name (up to 200 characters).",
  organization_slug: "Use 3–63 lowercase letters, numbers and hyphens.",
};

export function SignupPage() {
  const { coordinator } = useRuntime();
  const [closed, setClosed] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [slugEdited, setSlugEdited] = useState(false);
  const [retryLeft, startRetry] = useRetryCountdown();
  const [succeeded, setSucceeded] = useState(false);

  const form = useForm<SignupValues>({
    resolver: zodResolver(signupSchema),
    defaultValues: {
      full_name: "",
      email: "",
      password: "",
      organization_name: "",
      organization_slug: "",
    },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    const parsed = signupSchema.parse(values);
    try {
      await coordinator.signup(parsed);
      setSucceeded(true);
    } catch (error) {
      if (isApiError(error) && error.kind === "http" && error.status === 404) {
        setClosed(true);
        return;
      }
      if (isApiError(error) && error.status === 429) startRetry(error.retryAfter ?? 60);
      if (isApiError(error) && error.fieldErrors) {
        for (const name of Object.keys(error.fieldErrors)) {
          if (name in FIELD_COPY)
            form.setError(name as keyof SignupValues, { message: FIELD_COPY[name] });
        }
      }
      setFormError(policyDetail(error) ?? errorMessage(error, "signup"));
    }
  });

  if (closed) {
    return (
      <CenteredCard
        icon={<DoorClosed />}
        title="Registration is closed"
        description="Ask an administrator for an invitation, then open the link they send you."
      >
        <Link
          to="/login"
          className={buttonVariants({
            variant: "primary",
            size: "lg",
            className: "w-full",
          })}
        >
          Back to sign in
        </Link>
      </CenteredCard>
    );
  }

  const nameField = form.register("organization_name", {
    onChange: (event: { target: { value: string } }) => {
      if (!slugEdited)
        form.setValue("organization_slug", slugify(event.target.value), {
          shouldValidate: false,
        });
    },
  });

  return (
    <CenteredCard title="Create your workspace" width={440}>
      <form noValidate onSubmit={onSubmit} className="flex flex-col gap-4">
        <Field id="signup-name" label="Full name" error={errors.full_name?.message}>
          {(a11y) => <Input {...a11y} autoComplete="name" {...form.register("full_name")} />}
        </Field>
        <Field id="signup-email" label="Work email" error={errors.email?.message}>
          {(a11y) => (
            <Input {...a11y} type="email" autoComplete="email" {...form.register("email")} />
          )}
        </Field>
        <Field
          id="signup-password"
          label="Password"
          error={errors.password?.message}
          hint={`${PASSWORD_MIN}–${PASSWORD_MAX} characters. A passphrase works well.`}
        >
          {(a11y) => (
            <Input
              {...a11y}
              type="password"
              autoComplete="new-password"
              {...form.register("password")}
            />
          )}
        </Field>
        <Field id="signup-org" label="Organization name" error={errors.organization_name?.message}>
          {(a11y) => <Input {...a11y} autoComplete="organization" {...nameField} />}
        </Field>
        <Field
          id="signup-slug"
          label="Workspace URL"
          error={errors.organization_slug?.message}
          hint={
            <>
              Your workspace lives at{" "}
              <span className="font-mono">
                /w/{form.watch("organization_slug") || "your-workspace"}
              </span>
            </>
          }
        >
          {(a11y) => (
            <Input
              {...a11y}
              autoComplete="off"
              spellCheck={false}
              {...form.register("organization_slug", {
                onChange: () => setSlugEdited(true),
              })}
            />
          )}
        </Field>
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
          loading={isSubmitting || succeeded}
          disabled={retryLeft > 0}
        >
          Create workspace
        </Button>
        <p className="text-center text-small text-fg-muted">
          Already have an account?{" "}
          <Link to="/login" className="rounded text-fg underline underline-offset-2">
            Sign in
          </Link>
        </p>
      </form>
    </CenteredCard>
  );
}
