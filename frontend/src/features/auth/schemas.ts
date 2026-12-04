/**
 * Client-side validation mirroring the backend limits (backend/src/nexus/modules/identity/schemas.py
 * and core/security/passwords.py). The server stays authoritative; its 422s map back to fields.
 */
import { z } from "@/lib/zod";

/** Backend SLUG_PATTERN. */
export const SLUG_PATTERN = /^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$/;
/** Backend password policy (NFKC-normalized length 12–128); the request cap is 1024. */
export const PASSWORD_MIN = 12;
export const PASSWORD_MAX = 128;

const optionalSlug = z
  .string()
  .trim()
  .toLowerCase()
  .refine(
    (v) => v === "" || SLUG_PATTERN.test(v),
    "Use the workspace URL name, for example acme-ops.",
  );

export const loginSchema = z.object({
  // LoginRequest.email is a plain string (3–320), not EmailStr: keep the same rule.
  email: z
    .string()
    .trim()
    .min(3, "Enter your email address.")
    .max(320, "That email address is too long."),
  password: z.string().min(1, "Enter your password.").max(1024, "That password is too long."),
  tenant_slug: optionalSlug,
});

const newPassword = z
  .string()
  .min(PASSWORD_MIN, `Use at least ${PASSWORD_MIN} characters.`)
  .max(PASSWORD_MAX, `Use at most ${PASSWORD_MAX} characters.`)
  .refine((v) => !v.includes("\u0000"), "The password contains an invalid character.");

export const signupSchema = z.object({
  full_name: z.string().trim().max(200, "Use at most 200 characters."),
  email: z.email("Enter a valid email address.").max(320, "That email address is too long."),
  password: newPassword,
  organization_name: z
    .string()
    .trim()
    .min(1, "Enter your organization's name.")
    .max(200, "Use at most 200 characters."),
  organization_slug: z
    .string()
    .trim()
    .regex(
      SLUG_PATTERN,
      "Use 3–63 lowercase letters, numbers and hyphens, starting and ending with a letter or number.",
    ),
});

export const inviteSchema = z.object({
  full_name: z.string().trim().max(200, "Use at most 200 characters."),
  // An existing account enters its current password; a new account sets one (policy applies on
  // the server, which tells us which case it was).
  password: z.string().min(1, "Enter a password.").max(1024, "That password is too long."),
});

/** "Acme Ops, Inc." → "acme-ops-inc" (bounded to the slug rules). */
export function slugify(name: string): string {
  return name
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 63)
    .replace(/-+$/g, "");
}

export type LoginValues = z.input<typeof loginSchema>;
export type SignupValues = z.input<typeof signupSchema>;
export type InviteValues = z.input<typeof inviteSchema>;
