/**
 * Settings → Workspace and Settings → Models.
 *
 * - `GET /v1/tenant` (tenant:read) shows the workspace; `PATCH /v1/tenant` (tenant:update, user
 *   sessions only) renames it and changes the Quality opt-in.
 * - The Quality opt-in is the settings key `quality_models_enabled`, exactly `true`. Because the
 *   PATCH replaces the whole settings object, the change goes through `writeSetting`
 *   (queries.ts), which re-reads and preserves every other key.
 * - Models are read-only: routes are configured by the operator, and the API exposes no limits.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "@/lib/zod";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Badge, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { Field, Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { useModels } from "@/features/ask/AskProvider";
import { tierLabel } from "@/features/ask/presentation";
import { FormError } from "@/features/auth/FormError";
import { absoluteTime } from "@/lib/format";
import { Facts, Section, useReportError } from "./parts";
import {
  EXTERNAL_SETTING,
  QUALITY_SETTING,
  settingEnabled,
  useRenameWorkspace,
  useSetQuality,
  useWorkspace,
} from "./queries";

const nameSchema = z.object({
  name: z.string().trim().min(1, "Enter a workspace name.").max(200, "Use at most 200 characters."),
});

function Loading({ label }: { label: string }) {
  return (
    <LoadingRegion label={label}>
      <div className="flex flex-col gap-3">
        <Skeleton className="h-4 w-1/2" />
        <Skeleton className="h-4 w-1/3" />
        <Skeleton className="h-4 w-2/5" />
      </div>
    </LoadingRegion>
  );
}

export function WorkspaceSection() {
  const { can } = useCurrentSession();
  const toast = useToast();
  const report = useReportError();
  const workspace = useWorkspace();
  const rename = useRenameWorkspace();
  const setQuality = useSetQuality();
  const canEdit = can("tenant:update");
  const tenant = workspace.data;
  const [formError, setFormError] = useState<string | null>(null);
  const [confirmQuality, setConfirmQuality] = useState<boolean | null>(null);

  const form = useForm<z.input<typeof nameSchema>>({
    resolver: zodResolver(nameSchema),
    defaultValues: { name: "" },
  });
  // Fill the form from the server once; later refetches don't overwrite what is being typed.
  const loadedName = tenant?.name;
  useEffect(() => {
    if (loadedName !== undefined && !form.formState.isDirty) form.reset({ name: loadedName });
  }, [loadedName, form]);

  if (workspace.isPending) {
    return (
      <Section id="workspace-heading" title="Workspace">
        <Loading label="Loading workspace settings" />
      </Section>
    );
  }
  if (!tenant) {
    return (
      <ErrorState
        title="Couldn't load the workspace settings"
        error={workspace.error}
        onRetry={() => void workspace.refetch()}
      />
    );
  }

  const quality = settingEnabled(tenant, QUALITY_SETTING);
  const external = settingEnabled(tenant, EXTERNAL_SETTING);

  const onRename = form.handleSubmit(async (values) => {
    setFormError(null);
    const name = values.name.trim();
    if (name === tenant.name) return;
    try {
      const updated = await rename.mutateAsync(name);
      form.reset({ name: updated.name });
      toast({ title: "Workspace name saved.", tone: "success" });
    } catch (error) {
      if (isApiError(error) && error.status === 403) report("Couldn't save the name", error);
      else setFormError(policyDetail(error) ?? errorMessage(error));
    }
  });

  const applyQuality = async () => {
    if (confirmQuality === null) return;
    const target = confirmQuality;
    try {
      const updated = await setQuality.mutateAsync(target);
      const stored = settingEnabled(updated, QUALITY_SETTING);
      if (stored === target) {
        toast({
          title: target ? "Quality models enabled." : "Quality models disabled.",
          tone: "success",
        });
      } else {
        toast({
          title: "The setting didn't change",
          description: "The server kept the previous value.",
          tone: "error",
        });
      }
    } catch (error) {
      report("Couldn't change Quality access", error);
    } finally {
      setConfirmQuality(null);
    }
  };

  return (
    <div className="flex flex-col">
      <Section
        id="workspace-heading"
        title="Workspace"
        description="Basic details of this workspace."
      >
        <Facts
          rows={[
            [
              "Workspace URL",
              <span key="s" className="font-mono text-mono">
                /w/{tenant.slug}
              </span>,
            ],
            ["Plan", tenant.plan],
            ["Status", tenant.status],
            ["Created", absoluteTime(tenant.created_at)],
            ["Last changed", absoluteTime(tenant.updated_at)],
          ]}
        />
        {canEdit ? (
          <form noValidate onSubmit={onRename} className="mt-5 flex max-w-md flex-col gap-3">
            <Field id="workspace-name" label="Name" error={form.formState.errors.name?.message}>
              {(a11y) => <Input {...a11y} autoComplete="organization" {...form.register("name")} />}
            </Field>
            <FormError message={formError} />
            <div>
              <Button
                type="submit"
                variant="primary"
                loading={rename.isPending}
                disabled={!form.formState.isDirty}
              >
                Save name
              </Button>
            </div>
          </form>
        ) : (
          <p className="mt-4 text-body text-fg-muted">
            Name: <span className="text-fg">{tenant.name}</span>. Owners and admins can change it.
          </p>
        )}
      </Section>

      <Section
        id="quality-heading"
        title="Quality models"
        description="Slower, more thorough answer models. Members choose them per question on the Ask page."
        action={
          <Badge tone={quality ? "success" : "neutral"}>
            {quality ? "Enabled" : "Not enabled"}
          </Badge>
        }
      >
        <ul className="ml-5 flex list-disc flex-col gap-1 text-body text-fg-muted">
          <li>
            Quality answers run one at a time per workspace and count against a daily limit set by
            your operator.
          </li>
          <li>
            If a Quality model is busy, over its limit or unavailable, the question fails with a
            reason. Orbyte never answers with a different model instead.
          </li>
          <li>
            Whether a Quality model is installed is up to your operator; enabling access here
            doesn&apos;t add one.
          </li>
        </ul>
        {canEdit ? (
          <div className="mt-4">
            <Button
              variant="secondary"
              disabled={setQuality.isPending}
              onClick={() => setConfirmQuality(!quality)}
            >
              {quality ? "Disable Quality models" : "Enable Quality models"}
            </Button>
          </div>
        ) : (
          <p className="mt-4 text-body text-fg-muted">Owners and admins can change this.</p>
        )}
      </Section>

      <Section
        id="external-heading"
        title="External model providers"
        description="Whether questions may be sent to model providers outside your infrastructure."
        action={
          <Badge tone={external ? "warning" : "success"}>
            {external ? "Allowed" : "Not allowed"}
          </Badge>
        }
      >
        <p className="text-body text-fg-muted">
          {external
            ? "This workspace allows external providers for routes your operator marked as external."
            : "This workspace keeps inference local. Routes at external providers are refused."}{" "}
          This setting is shown for reference and can&apos;t be changed here.
        </p>
      </Section>

      <ConfirmDialog
        open={confirmQuality !== null}
        onOpenChange={(open) => !open && setConfirmQuality(null)}
        title={confirmQuality ? "Enable Quality models?" : "Disable Quality models?"}
        description={
          confirmQuality
            ? "Everyone in this workspace who can choose a model will be able to ask with Quality models, within the workspace's limits."
            : "Questions asked with a Quality model will be refused until it is enabled again. Other models keep working."
        }
        confirmLabel={confirmQuality ? "Enable" : "Disable"}
        pending={setQuality.isPending}
        onConfirm={() => void applyQuality()}
      />
    </div>
  );
}

export function ModelsSection() {
  const { query } = useModels();
  return (
    <Section
      id="models-heading"
      title="Models"
      description="The answer models available to this workspace. Routes are configured by your Orbyte operator."
    >
      {query.isPending ? (
        <Loading label="Loading models" />
      ) : query.isError ? (
        <ErrorState
          title="Couldn't load the models"
          error={query.error}
          onRetry={() => void query.refetch()}
        />
      ) : query.data.items.length === 0 ? (
        <p className="text-body text-fg-muted">
          No model routes are configured. Ask shows sources only until one is.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-body">
            <caption className="sr-only">Model routes of this workspace</caption>
            <thead>
              <tr className="border-b border-border text-left text-caption font-medium text-fg-muted">
                <th scope="col" className="h-9 pr-4">
                  Name
                </th>
                <th scope="col" className="h-9 pr-4">
                  Tier
                </th>
                <th scope="col" className="h-9 pr-4">
                  Runs
                </th>
                <th scope="col" className="h-9">
                  Access
                </th>
              </tr>
            </thead>
            <tbody>
              {query.data.items.map((model) => (
                <tr key={model.model} className="border-b border-border last:border-b-0">
                  <td className="h-11 pr-4 font-mono text-mono text-fg">{model.model}</td>
                  <td className="pr-4 text-fg">{tierLabel(model)}</td>
                  <td className="pr-4 text-fg-muted">
                    {model.external ? "External provider" : "Locally"}
                  </td>
                  <td>
                    <Badge tone={model.available ? "success" : "neutral"}>
                      {model.available ? "Available" : "Not enabled"}
                    </Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-4 text-small text-fg-muted">
        Which model answers by default is set by your operator and isn&apos;t shown here. Usage and
        limits aren&apos;t available in the app yet.
      </p>
    </Section>
  );
}
