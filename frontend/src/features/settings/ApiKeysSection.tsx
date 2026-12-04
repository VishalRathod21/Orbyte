/**
 * Settings → API keys (`apikeys:manage`, user sessions only).
 *
 * - `GET /v1/api-keys?status=` lists metadata only (name, prefix, role, status, dates).
 * - `POST /v1/api-keys {name, role, expires_at?}` returns the full secret exactly once. It is held
 *   in this component's state while the one-time dialog is open, and nowhere else.
 * - `DELETE /v1/api-keys/{id}` revokes; a revoked key can't be reactivated.
 * - Keys may only carry the developer, member or viewer roles, at or below the creator's rank.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { KeyRound } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "@/lib/zod";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import type { ApiKeyOut } from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Badge,
  ErrorState,
  LoadingRegion,
  Skeleton,
  type StatusTone,
} from "@/components/ui/feedback";
import { Field, Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { FormError } from "@/features/auth/FormError";
import { absoluteTime, relativeTime } from "@/lib/format";
import { OneTimeSecretDialog, Section, selectClass, useReportError } from "./parts";
import {
  API_KEY_ROLES,
  assignableRoles,
  createApiKey,
  useApiKeys,
  useInvalidateApiKeys,
  useMemberDirectory,
  useRevokeApiKey,
  useRoles,
  type ApiKeyStatusFilter,
} from "./queries";

// Milestone 4.1: every key expires; 90 days unless another lifetime is chosen (approved policy).
const EXPIRY_DAYS = ["90", "7", "30", "180", "365", "730"] as const;

const keySchema = z.object({
  name: z.string().trim().min(1, "Give the key a name.").max(100, "Use at most 100 characters."),
  role: z.string().min(1, "Choose a role."),
  expires: z.enum(EXPIRY_DAYS),
});

const TONE: Record<string, StatusTone> = {
  active: "success",
  expired: "neutral",
  revoked: "neutral",
};

export function ApiKeysSection() {
  const { me } = useCurrentSession();
  const toast = useToast();
  const report = useReportError();
  const [status, setStatus] = useState<ApiKeyStatusFilter>("active");
  const keys = useApiKeys(status);
  const roles = useRoles();
  const directory = useMemberDirectory();
  const revoke = useRevokeApiKey();
  const [createOpen, setCreateOpen] = useState(false);
  const [revoking, setRevoking] = useState<ApiKeyOut | null>(null);
  const items = keys.data?.pages.flatMap((p) => p.items) ?? [];
  const keyRoles = assignableRoles(roles.data, me.role)
    .map((r) => r.name)
    .filter((name) => (API_KEY_ROLES as readonly string[]).includes(name));

  const confirmRevoke = async () => {
    if (!revoking) return;
    const key = revoking;
    try {
      await revoke.mutateAsync(key.id);
      toast({ title: `Key "${key.name}" revoked. It stops working immediately.`, tone: "success" });
    } catch (error) {
      report("Couldn't revoke the key", error, {
        404: "That key no longer exists or was already revoked.",
      });
    } finally {
      setRevoking(null);
    }
  };

  return (
    <div className="flex flex-col">
      <Section
        wide
        id="keys-heading"
        title="API keys"
        description="Keys let scripts and integrations use this workspace's API. They can't manage members, settings or other keys."
        action={
          <Button variant="primary" onClick={() => setCreateOpen(true)}>
            <KeyRound aria-hidden="true" />
            Create API key
          </Button>
        }
      >
        <label className="mb-3 flex items-center gap-2 text-small text-fg-muted">
          Show
          <select
            className={selectClass}
            value={status}
            onChange={(event) => setStatus(event.target.value as ApiKeyStatusFilter)}
          >
            <option value="active">Active</option>
            <option value="expired">Expired</option>
            <option value="revoked">Revoked</option>
          </select>
        </label>
        {keys.isPending ? (
          <LoadingRegion label="Loading API keys">
            <div className="flex flex-col gap-3">
              <Skeleton className="h-5 w-2/3" />
              <Skeleton className="h-5 w-1/2" />
            </div>
          </LoadingRegion>
        ) : keys.isError && !keys.data ? (
          <ErrorState
            title="Couldn't load API keys"
            error={keys.error}
            onRetry={() => void keys.refetch()}
          />
        ) : items.length === 0 ? (
          <p className="text-body text-fg-muted">
            {status === "active"
              ? "No active API keys. Create one to connect a script or integration."
              : `No ${status} keys.`}
          </p>
        ) : (
          <ul aria-label={`${status} API keys`} className="flex flex-col">
            {items.map((key) => {
              const creator = directory.get(key.created_by);
              return (
                <li
                  key={key.id}
                  className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border py-2 last:border-b-0"
                >
                  <div className="min-w-0 flex-1 basis-56">
                    <p className="truncate font-medium text-fg">{key.name}</p>
                    <p className="text-small text-fg-muted">
                      <span className="font-mono text-mono">{key.prefix}…</span> · {key.role} ·
                      created by {creator ? creator.full_name || creator.email : "a former member"}{" "}
                      · {relativeTime(key.created_at)}
                    </p>
                  </div>
                  <Badge tone={TONE[key.status] ?? "neutral"}>{key.status}</Badge>
                  <span className="text-small text-fg-muted">
                    {key.status === "revoked" && key.revoked_at
                      ? `Revoked ${absoluteTime(key.revoked_at)}`
                      : key.expires_at
                        ? `${key.status === "expired" ? "Expired" : "Expires"} ${absoluteTime(key.expires_at)}`
                        : "No expiry"}
                    {" · "}
                    {key.last_used_at
                      ? `last used ${relativeTime(key.last_used_at)}`
                      : "never used"}
                  </span>
                  {key.status === "active" ? (
                    <Button
                      variant="danger"
                      aria-label={`Revoke key ${key.name}`}
                      onClick={() => setRevoking(key)}
                    >
                      Revoke
                    </Button>
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
        {keys.hasNextPage ? (
          <div className="mt-3">
            <Button
              variant="secondary"
              loading={keys.isFetchingNextPage}
              onClick={() => void keys.fetchNextPage()}
            >
              Load more
            </Button>
          </div>
        ) : null}
      </Section>

      <CreateKeyDialog open={createOpen} onOpenChange={setCreateOpen} roles={keyRoles} />
      <ConfirmDialog
        open={revoking !== null}
        onOpenChange={(open) => !open && setRevoking(null)}
        title={`Revoke "${revoking?.name ?? ""}"?`}
        description="Anything using this key stops working immediately. A revoked key can't be turned back on."
        confirmLabel="Revoke key"
        tone="danger"
        pending={revoke.isPending}
        onConfirm={() => void confirmRevoke()}
      />
    </div>
  );
}

function CreateKeyDialog({
  open,
  onOpenChange,
  roles,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  roles: string[];
}) {
  const api = useApi();
  const invalidate = useInvalidateApiKeys();
  const [formError, setFormError] = useState<string | null>(null);
  // The secret, in component state only: never cached, stored or logged.
  const [created, setCreated] = useState<{ name: string; secret: string } | null>(null);
  const form = useForm<z.input<typeof keySchema>>({
    resolver: zodResolver(keySchema),
    defaultValues: { name: "", role: "", expires: "90" },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      const days = Number(values.expires);
      const result = await createApiKey(api, {
        name: values.name.trim(),
        role: values.role,
        expires_at: new Date(Date.now() + days * 86_400_000).toISOString(),
      });
      setCreated({ name: result.api_key.name, secret: result.secret });
      form.reset();
      onOpenChange(false);
      void invalidate();
    } catch (error) {
      setFormError(
        isApiError(error) && error.status === 403
          ? "Your role can't create a key with that role."
          : (policyDetail(error) ?? errorMessage(error)),
      );
    }
  });

  return (
    <>
      <Dialog open={open} onOpenChange={(next) => (isSubmitting ? undefined : onOpenChange(next))}>
        <DialogContent width="form">
          <DialogHeader>
            <DialogTitle>Create an API key</DialogTitle>
            <DialogDescription>
              The key is shown once, right after you create it. Store it somewhere safe.
            </DialogDescription>
          </DialogHeader>
          <form noValidate onSubmit={onSubmit} className="flex flex-col gap-4">
            <Field
              id="key-name"
              label="Name"
              error={errors.name?.message}
              hint="What will use this key, for example “Docs sync”."
            >
              {(a11y) => <Input {...a11y} autoComplete="off" {...form.register("name")} />}
            </Field>
            <Field
              id="key-role"
              label="Role"
              error={errors.role?.message}
              hint="Keys can be developer, member or viewer, at or below your own role."
            >
              {(a11y) => (
                <select {...a11y} className={selectClass} {...form.register("role")}>
                  <option value="">Choose a role…</option>
                  {roles.map((role) => (
                    <option key={role} value={role}>
                      {role}
                    </option>
                  ))}
                </select>
              )}
            </Field>
            <Field
              id="key-expires"
              label="Expires"
              error={errors.expires?.message}
              hint="Every key expires. Create a new one before then."
            >
              {(a11y) => (
                <select {...a11y} className={selectClass} {...form.register("expires")}>
                  <option value="90">In 90 days (default)</option>
                  <option value="7">In 7 days</option>
                  <option value="30">In 30 days</option>
                  <option value="180">In 180 days</option>
                  <option value="365">In 1 year</option>
                  <option value="730">In 2 years</option>
                </select>
              )}
            </Field>
            <FormError message={formError} />
            <DialogFooter>
              <Button
                type="button"
                variant="secondary"
                onClick={() => onOpenChange(false)}
                disabled={isSubmitting}
              >
                Cancel
              </Button>
              <Button type="submit" variant="primary" loading={isSubmitting}>
                Create key
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <OneTimeSecretDialog
        open={created !== null}
        title={`Copy your new key “${created?.name ?? ""}”`}
        description="This is the only time the full key is shown. If you lose it, revoke it and create a new one."
        label="API key"
        value={created?.secret ?? ""}
        onClose={() => setCreated(null)}
      />
    </>
  );
}
