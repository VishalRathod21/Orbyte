/**
 * Settings → Profile and Settings → Password & security.
 *
 * - Profile is read-only: the API has `GET /v1/me` and no endpoint to change a name or email.
 * - Password change is `POST /v1/me/password {current_password, new_password}`. Confirmation is a
 *   client-side check only (the API takes no confirmation field).
 * - Password reset by email does not exist (BD-5), and neither does a list of sessions (BD-12).
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { Eye, EyeOff } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "@/lib/zod";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { Field, Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { FormError } from "@/features/auth/FormError";
import { PASSWORD_MAX, PASSWORD_MIN } from "@/features/auth/schemas";
import { useRetryCountdown } from "@/features/auth/useRetryCountdown";
import { Facts, Section, Unavailable } from "./parts";
import { changePassword } from "./queries";

export function ProfileSection() {
  const { me } = useCurrentSession();
  return (
    <div className="flex flex-col">
      <Section id="profile-heading" title="Profile" description="How you appear in this workspace.">
        <Facts
          rows={[
            ["Name", me.user.full_name || "Not set"],
            ["Email", me.user.email],
            ["Role in this workspace", me.role],
            ["Workspaces", me.tenants.map((t) => `${t.name} (${t.role})`).join(", ")],
          ]}
        />
      </Section>
      <Unavailable title="Editing your profile isn't available yet">
        Orbyte has no way to change a name or email address from the app yet. An operator can
        correct them.
      </Unavailable>
    </div>
  );
}

export const passwordSchema = z
  .object({
    current_password: z
      .string()
      .min(1, "Enter your current password.")
      .max(1024, "That password is too long."),
    new_password: z
      .string()
      .min(PASSWORD_MIN, `Use at least ${PASSWORD_MIN} characters.`)
      .max(PASSWORD_MAX, `Use at most ${PASSWORD_MAX} characters.`)
      .refine((v) => !v.includes("\u0000"), "The password contains an invalid character."),
    confirm: z.string(),
  })
  .refine((v) => v.new_password === v.confirm, {
    path: ["confirm"],
    message: "The passwords don't match.",
  })
  .refine((v) => v.new_password !== v.current_password, {
    path: ["new_password"],
    message: "Choose a password different from the current one.",
  });

type PasswordValues = z.input<typeof passwordSchema>;

export function SecuritySection() {
  const { logout } = useCurrentSession();
  const toast = useToast();
  const api = useApi();
  const [show, setShow] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [retryLeft, startRetry] = useRetryCountdown();
  const form = useForm<PasswordValues>({
    resolver: zodResolver(passwordSchema),
    defaultValues: { current_password: "", new_password: "", confirm: "" },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      await changePassword(api, {
        current_password: values.current_password,
        new_password: values.new_password,
      });
      form.reset();
      toast({
        title: "Password changed.",
        description: "Your other sessions were signed out. This one stays signed in.",
        tone: "success",
      });
    } catch (error) {
      // The entered values are kept so nothing has to be typed again, except after a wrong
      // current password, where only that field is cleared.
      if (isApiError(error) && error.kind === "http" && error.status === 401) {
        form.setError("current_password", { message: "The current password is incorrect." });
        form.setFocus("current_password");
        return;
      }
      if (isApiError(error) && error.status === 429) startRetry(error.retryAfter ?? 30);
      if (isApiError(error) && error.fieldErrors?.new_password) {
        form.setError("new_password", {
          message: `Use ${PASSWORD_MIN}–${PASSWORD_MAX} characters.`,
        });
      }
      setFormError(policyDetail(error) ?? errorMessage(error));
    }
  });

  const type = show ? "text" : "password";
  return (
    <div className="flex flex-col">
      <Section
        id="password-heading"
        title="Change password"
        description="Changing your password signs out your other sessions in every workspace."
        action={
          <button
            type="button"
            onClick={() => setShow((v) => !v)}
            aria-pressed={show}
            className="inline-flex items-center gap-1 rounded text-small text-fg-muted hover:text-fg"
          >
            {show ? (
              <EyeOff className="size-3.5" aria-hidden="true" />
            ) : (
              <Eye className="size-3.5" aria-hidden="true" />
            )}
            {show ? "Hide passwords" : "Show passwords"}
          </button>
        }
      >
        <form noValidate onSubmit={onSubmit} className="flex max-w-md flex-col gap-4">
          <Field id="pw-current" label="Current password" error={errors.current_password?.message}>
            {(a11y) => (
              <Input
                {...a11y}
                type={type}
                autoComplete="current-password"
                {...form.register("current_password")}
              />
            )}
          </Field>
          <Field
            id="pw-new"
            label="New password"
            error={errors.new_password?.message}
            hint={`${PASSWORD_MIN}–${PASSWORD_MAX} characters. A passphrase works well.`}
          >
            {(a11y) => (
              <Input
                {...a11y}
                type={type}
                autoComplete="new-password"
                {...form.register("new_password")}
              />
            )}
          </Field>
          <Field id="pw-confirm" label="Confirm new password" error={errors.confirm?.message}>
            {(a11y) => (
              <Input
                {...a11y}
                type={type}
                autoComplete="new-password"
                {...form.register("confirm")}
              />
            )}
          </Field>
          <FormError
            message={
              retryLeft > 0 ? `Too many attempts. Try again in ${retryLeft} seconds.` : formError
            }
          />
          <div>
            <Button type="submit" variant="primary" loading={isSubmitting} disabled={retryLeft > 0}>
              Change password
            </Button>
          </div>
        </form>
      </Section>

      <Section
        id="session-heading"
        title="This session"
        description="Signing out here signs out every Orbyte tab in this browser."
      >
        <Button variant="secondary" onClick={() => void logout()}>
          Log out
        </Button>
      </Section>

      <Unavailable title="Password reset by email isn't available">
        If you forget your password, an Orbyte administrator can set a temporary one. Orbyte
        doesn&apos;t send reset emails.
      </Unavailable>
      <Unavailable title="Viewing your other sessions isn't available yet">
        Orbyte can&apos;t list or end individual sessions from the app. Changing your password ends
        all of your other sessions.
      </Unavailable>
    </div>
  );
}
