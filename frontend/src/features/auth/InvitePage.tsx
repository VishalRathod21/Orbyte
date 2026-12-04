/**
 * A4 Accept invitation (screen-specifications.md). The token comes from the link (`?token=`); it
 * is moved into memory and removed from the address bar and history immediately (stricter than the
 * spec's "after success": the token is a credential and should not sit in history while the user
 * types). It is never displayed. Reloading the page therefore needs the link again.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { MailQuestion } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { Link, useNavigate } from "react-router";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import { useRuntime } from "@/auth/RuntimeContext";
import { CenteredCard } from "@/components/CenteredCard";
import { Button, buttonVariants } from "@/components/ui/button";
import { Field, Input } from "@/components/ui/input";
import { FormError } from "./FormError";
import { inviteSchema, type InviteValues } from "./schemas";
import { useRetryCountdown } from "./useRetryCountdown";

const TOKEN_MAX = 64; // InvitationAcceptRequest.token

/** The token for this page load, held in memory only (survives StrictMode double renders). */
let memoryToken: string | null = null;

/** Read `token` from the current URL, then strip it from the address bar and history entry. */
export function takeInvitationToken(): string | null {
  const url = new URL(window.location.href);
  const token = url.searchParams.get("token");
  if (token !== null) {
    url.searchParams.delete("token");
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
    memoryToken = token.length > 0 && token.length <= TOKEN_MAX ? token : "";
  }
  return memoryToken;
}

export function forgetInvitationToken(): void {
  memoryToken = null;
}

export function InvitePage() {
  const { coordinator } = useRuntime();
  const navigate = useNavigate();
  const [token] = useState(takeInvitationToken);
  const [formError, setFormError] = useState<string | null>(null);
  const [retryLeft, startRetry] = useRetryCountdown();

  const form = useForm<InviteValues>({
    resolver: zodResolver(inviteSchema),
    defaultValues: { full_name: "", password: "" },
  });
  const { errors, isSubmitting } = form.formState;

  if (!token) {
    return (
      <CenteredCard
        icon={<MailQuestion />}
        title="Open your invitation link"
        description={
          token === ""
            ? "This invitation link is incomplete or malformed. Ask for a new one."
            : "To join a workspace, open the invitation link an administrator shared with you."
        }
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

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    const parsed = inviteSchema.parse(values);
    try {
      const session = await coordinator.acceptInvitation({
        token,
        password: parsed.password,
        ...(parsed.full_name ? { full_name: parsed.full_name } : {}),
      });
      forgetInvitationToken();
      navigate(`/w/${session.tenant.slug}`, { replace: true });
    } catch (error) {
      if (isApiError(error) && error.status === 429) startRetry(error.retryAfter ?? 60);
      setFormError(policyDetail(error) ?? errorMessage(error, "invite"));
    }
  });

  return (
    <CenteredCard
      title="Accept your invitation"
      description="New to Orbyte? Choose a password. Already have an account? Enter its current password."
    >
      <form noValidate onSubmit={onSubmit} className="flex flex-col gap-4">
        <Field id="invite-name" label="Full name (optional)" error={errors.full_name?.message}>
          {(a11y) => <Input {...a11y} autoComplete="name" {...form.register("full_name")} />}
        </Field>
        <Field
          id="invite-password"
          label="Password"
          error={errors.password?.message}
          hint="New accounts need 12–128 characters."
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
          loading={isSubmitting}
          disabled={retryLeft > 0}
        >
          Join workspace
        </Button>
      </form>
    </CenteredCard>
  );
}
