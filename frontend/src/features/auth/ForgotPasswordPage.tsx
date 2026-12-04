/**
 * A3 Forgot password. There is no self-service reset API (BD-5): operators reset passwords with
 * `nexus users reset-password`. No form, so nothing appears to be sent.
 */
import { KeyRound } from "lucide-react";
import { Link } from "react-router";
import { CenteredCard } from "@/components/CenteredCard";
import { buttonVariants } from "@/components/ui/button";

export function ForgotPasswordPage() {
  return (
    <CenteredCard
      icon={<KeyRound />}
      title="Forgot your password?"
      description="Password resets are done by your Orbyte administrator. Contact them to get a temporary password."
    >
      <Link
        to="/login"
        className={buttonVariants({ variant: "primary", size: "lg", className: "w-full" })}
      >
        Back to sign in
      </Link>
    </CenteredCard>
  );
}
