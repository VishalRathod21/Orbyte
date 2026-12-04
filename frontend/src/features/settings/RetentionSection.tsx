/**
 * Settings → Data retention (Milestone 4.1).
 *
 * - `GET /v1/retention` (tenant:read): the effective policy, this workspace's overrides, the
 *   platform defaults and limits, and whether the caller may edit (`can_edit`: owners only).
 * - `PUT /v1/retention`: owners change values within the limits; an empty field returns it to the
 *   platform default (`null`). The server and the database enforce both rules again.
 * - Legal holds are not shown here: operators place them, and they always win over these values.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "@/lib/zod";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import type { RetentionOut } from "@/api/types";
import { Button } from "@/components/ui/button";
import { ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { Field, Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { FormError } from "@/features/auth/FormError";
import { plural } from "@/lib/format";
import { Facts, Section, useReportError } from "./parts";
import { useRetention, useUpdateRetention } from "./queries";

export const RETENTION_FIELDS = [
  {
    key: "deleted_document_grace_days",
    label: "Deleted documents",
    describe: (days: number) =>
      `Permanently purged ${plural(days, "day")} after deletion (file, text and search index).`,
  },
  {
    key: "conversation_days",
    label: "Conversations",
    describe: (days: number) => `Deleted ${plural(days, "day")} after their last message.`,
  },
  {
    key: "agent_run_days",
    label: "Agent runs",
    describe: (days: number) =>
      `Deleted with their timeline and approvals ${plural(days, "day")} after they finish.`,
  },
  {
    key: "eval_answer_days",
    label: "Evaluation answers",
    describe: (days: number) =>
      `Answer text removed after ${plural(days, "day")}; scores and summaries stay.`,
  },
  {
    key: "audit_days",
    label: "Audit log",
    describe: (days: number) => `Kept for ${plural(days, "day")}.`,
  },
] as const;

type FieldKey = (typeof RETENTION_FIELDS)[number]["key"];
type FormValues = Record<FieldKey, string>;

function schemaFor(policy: RetentionOut) {
  const shape = Object.fromEntries(
    RETENTION_FIELDS.map(({ key, label }) => {
      const { min, max } = policy.bounds[key] ?? { min: 1, max: 3650 };
      return [
        key,
        z
          .string()
          .trim()
          .refine(
            (v) => v === "" || (/^\d+$/.test(v) && Number(v) >= min && Number(v) <= max),
            `${label}: enter ${min}–${max} days, or leave empty for the default.`,
          ),
      ];
    }),
  );
  return z.object(shape as Record<FieldKey, z.ZodString>);
}

function toForm(policy: RetentionOut): FormValues {
  return Object.fromEntries(
    RETENTION_FIELDS.map(({ key }) => [key, policy.overrides[key]?.toString() ?? ""]),
  ) as FormValues;
}

export function RetentionSection() {
  const query = useRetention();
  const policy = query.data;
  if (query.isPending) {
    return (
      <Section id="retention-heading" title="Data retention">
        <LoadingRegion label="Loading retention settings">
          <div className="flex flex-col gap-3">
            <Skeleton className="h-4 w-1/2" />
            <Skeleton className="h-4 w-2/5" />
          </div>
        </LoadingRegion>
      </Section>
    );
  }
  if (!policy) {
    return (
      <ErrorState
        title="Couldn't load the retention settings"
        error={query.error}
        onRetry={() => void query.refetch()}
      />
    );
  }
  return <RetentionView policy={policy} />;
}

function RetentionView({ policy }: { policy: RetentionOut }) {
  const toast = useToast();
  const report = useReportError();
  const update = useUpdateRetention();
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<FormValues>({
    resolver: zodResolver(schemaFor(policy)),
    defaultValues: toForm(policy),
  });
  const { errors, isDirty } = form.formState;
  // Refill from the server when its values change (after a save), never over unsaved typing.
  const serverValues = JSON.stringify(policy.overrides);
  useEffect(() => {
    if (!form.formState.isDirty) form.reset(toForm(policy));
  }, [serverValues, form, policy]);

  const onSave = form.handleSubmit(async (values) => {
    setFormError(null);
    const body = Object.fromEntries(
      RETENTION_FIELDS.map(({ key }) => [key, values[key] === "" ? null : Number(values[key])]),
    );
    try {
      const saved = await update.mutateAsync(body);
      form.reset(toForm(saved));
      toast({ title: "Retention settings saved.", tone: "success" });
    } catch (error) {
      if (isApiError(error) && error.status === 403) report("Couldn't save", error);
      else setFormError(policyDetail(error) ?? errorMessage(error));
    }
  });

  return (
    <div className="flex flex-col">
      <Section
        id="retention-heading"
        title="Data retention"
        description="How long this workspace keeps each kind of record before it is permanently deleted."
      >
        <Facts
          rows={RETENTION_FIELDS.map(({ key, label, describe }) => [
            label,
            <span key={key}>
              {describe(policy.effective[key] ?? policy.defaults[key] ?? 0)}
              {policy.overrides[key] == null ? (
                <span className="text-fg-muted"> (default)</span>
              ) : null}
            </span>,
          ])}
        />
        <ul className="mt-5 ml-5 flex list-disc flex-col gap-1 text-body text-fg-muted">
          <li>
            A legal hold placed by your operator stops every automatic deletion it covers, whatever
            these settings say.
          </li>
          <li>
            A conversation you delete is permanently removed{" "}
            {plural(policy.platform.deleted_conversation_grace_days, "day")} later.
          </li>
          <li>
            Backups are kept for {plural(policy.platform.backup_retention_days, "day")}. A deleted
            record can remain in a backup until that backup expires; restores re-apply deletions.
          </li>
          <li>
            New API keys expire after {plural(policy.platform.api_key_default_expiry_days, "day")}{" "}
            unless another lifetime is chosen.
          </li>
        </ul>
      </Section>

      <Section
        id="retention-edit-heading"
        title="Change retention"
        description="Shorter periods delete records sooner. Changes apply from the next deletion or daily check."
      >
        {policy.can_edit ? (
          <form noValidate onSubmit={onSave} className="flex max-w-md flex-col gap-4">
            {RETENTION_FIELDS.map(({ key, label }) => {
              const bound = policy.bounds[key];
              return (
                <Field
                  key={key}
                  id={`retention-${key}`}
                  label={`${label} (days)`}
                  error={errors[key]?.message}
                  hint={`${bound?.min ?? 1}–${bound?.max ?? 3650} days. Empty: the default, ${plural(
                    policy.defaults[key] ?? 0,
                    "day",
                  )}.`}
                >
                  {(a11y) => (
                    <Input
                      {...a11y}
                      inputMode="numeric"
                      autoComplete="off"
                      placeholder={String(policy.defaults[key] ?? "")}
                      {...form.register(key)}
                    />
                  )}
                </Field>
              );
            })}
            <FormError message={formError} />
            <div>
              <Button
                type="submit"
                variant="primary"
                loading={update.isPending}
                disabled={!isDirty}
              >
                Save retention settings
              </Button>
            </div>
          </form>
        ) : (
          <p className="text-body text-fg-muted">Only workspace owners can change these periods.</p>
        )}
      </Section>
    </div>
  );
}
