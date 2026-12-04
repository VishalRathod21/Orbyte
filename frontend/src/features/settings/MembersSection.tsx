/**
 * Settings → Members: the member list (`members:read`), and for `members:manage` (user sessions
 * only) role changes, removals and invitations.
 *
 * The backend's rules decide what is offered, and it enforces them again on every call:
 * nobody changes their own role; roles can only be assigned, changed or removed at or below the
 * actor's own rank; the last owner can't be demoted or removed.
 *
 * Invitations: Nexus sends no email (BD-7). Creating one returns a token once; this page turns
 * it into the link to this app's own accept page and shows it once, for the inviter to share.
 */
import { zodResolver } from "@hookform/resolvers/zod";
import { UserPlus } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "@/lib/zod";
import { errorMessage, isApiError, policyDetail } from "@/api/errors";
import type { InvitationOut, MemberOut } from "@/api/types";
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
  assignableRoles,
  createInvitation,
  rankOf,
  useChangeRole,
  useInvalidateMembers,
  useInvitations,
  useMemberDirectory,
  useMembers,
  useRemoveMember,
  useRevokeInvitation,
  useRoles,
  type InvitationStatusFilter,
  type MemberStatusFilter,
} from "./queries";

const inviteSchema = z.object({
  email: z.email("Enter a valid email address.").max(320, "That email address is too long."),
  role: z.string().min(1, "Choose a role."),
});

const INVITATION_TONE: Record<string, StatusTone> = {
  pending: "warning",
  accepted: "success",
  expired: "neutral",
  revoked: "neutral",
};

function Rows({ label }: { label: string }) {
  return (
    <LoadingRegion label={label}>
      <div className="flex flex-col gap-3">
        <Skeleton className="h-5 w-2/3" />
        <Skeleton className="h-5 w-1/2" />
        <Skeleton className="h-5 w-3/5" />
      </div>
    </LoadingRegion>
  );
}

const th = "label h-9 pr-4 text-left";

export function MembersSection() {
  const { me, can } = useCurrentSession();
  const toast = useToast();
  const report = useReportError();
  const canManage = can("members:manage");
  const [status, setStatus] = useState<MemberStatusFilter>("active");
  const members = useMembers(status);
  const roles = useRoles();
  const changeRole = useChangeRole();
  const remove = useRemoveMember();
  const [roleChange, setRoleChange] = useState<{ member: MemberOut; role: string } | null>(null);
  const [removing, setRemoving] = useState<MemberOut | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);

  const myRank = rankOf(roles.data, me.role);
  const assignable = assignableRoles(roles.data, me.role);
  const items = members.data?.pages.flatMap((p) => p.items) ?? [];

  /** May the caller change or remove this member? Mirrors the backend's authority rules. */
  const manageable = (member: MemberOut): { ok: boolean; why: string | null } => {
    if (!canManage) return { ok: false, why: null };
    if (member.status !== "active") return { ok: false, why: null };
    if (member.user.id === me.user.id) return { ok: false, why: "You can't change your own role." };
    const rank = rankOf(roles.data, member.role);
    if (myRank === null || rank === null) return { ok: false, why: null };
    if (rank > myRank) return { ok: false, why: `Only a higher role can manage ${member.role}s.` };
    return { ok: true, why: null };
  };

  const confirmRole = async () => {
    if (!roleChange) return;
    const { member, role } = roleChange;
    try {
      await changeRole.mutateAsync({ membershipId: member.membership_id, role });
      toast({
        title: `${member.user.full_name || member.user.email} is now ${role}.`,
        tone: "success",
      });
    } catch (error) {
      report("Couldn't change the role", error, {
        403: "That change isn't allowed for your role, or the member's role changed.",
        409: "That change isn't possible: a workspace must keep at least one owner.",
        404: "That member is no longer in this workspace.",
      });
    } finally {
      setRoleChange(null);
    }
  };

  const confirmRemove = async () => {
    if (!removing) return;
    const member = removing;
    try {
      await remove.mutateAsync(member.membership_id);
      toast({
        title: `${member.user.full_name || member.user.email} was removed.`,
        tone: "success",
      });
    } catch (error) {
      report("Couldn't remove the member", error, {
        403: "You can't remove this member with your role.",
        409: "That isn't possible: a workspace must keep at least one owner.",
        404: "That member was already removed.",
      });
    } finally {
      setRemoving(null);
    }
  };

  return (
    <div className="flex flex-col">
      <Section
        wide
        id="members-heading"
        title="Members"
        description="People with access to this workspace."
        action={
          canManage ? (
            <Button variant="primary" onClick={() => setInviteOpen(true)}>
              <UserPlus aria-hidden="true" />
              Invite member
            </Button>
          ) : undefined
        }
      >
        <label className="mb-3 flex items-center gap-2 text-small text-fg-muted">
          Show
          <select
            className={selectClass}
            value={status}
            onChange={(event) => setStatus(event.target.value as MemberStatusFilter)}
          >
            <option value="active">Active members</option>
            <option value="revoked">Removed members</option>
          </select>
        </label>
        {members.isPending ? (
          <Rows label="Loading members" />
        ) : members.isError && !members.data ? (
          <ErrorState
            title="Couldn't load members"
            error={members.error}
            onRetry={() => void members.refetch()}
          />
        ) : items.length === 0 ? (
          <p className="text-body text-fg-muted">
            {status === "active"
              ? "No active members."
              : "No one has been removed from this workspace."}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-body">
              <caption className="sr-only">Workspace members</caption>
              <thead>
                <tr className="border-b border-border">
                  <th scope="col" className={th}>
                    Member
                  </th>
                  <th scope="col" className={th}>
                    Role
                  </th>
                  <th scope="col" className={`${th} hidden md:table-cell`}>
                    Joined
                  </th>
                  <th scope="col" className={th}>
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {items.map((member) => {
                  const name = member.user.full_name || member.user.email;
                  const rule = manageable(member);
                  const isMe = member.user.id === me.user.id;
                  return (
                    <tr
                      key={member.membership_id}
                      className="border-b border-border last:border-b-0"
                    >
                      <td className="py-3.5 pr-6">
                        <span className="block font-medium text-fg">
                          {name}
                          {isMe ? <span className="font-normal text-fg-muted"> (you)</span> : null}
                        </span>
                        <span className="block text-small text-fg-muted">{member.user.email}</span>
                      </td>
                      <td className="pr-6">
                        {rule.ok ? (
                          <select
                            aria-label={`Role of ${name}`}
                            className={selectClass}
                            value={member.role}
                            onChange={(event) =>
                              setRoleChange({ member, role: event.target.value })
                            }
                          >
                            {/* The current role is always listed, even if the caller couldn't assign it. */}
                            {[...new Set([member.role, ...assignable.map((r) => r.name)])].map(
                              (role) => (
                                <option key={role} value={role}>
                                  {role}
                                </option>
                              ),
                            )}
                          </select>
                        ) : (
                          <span className="text-fg" title={rule.why ?? undefined}>
                            {member.role}
                            {member.status !== "active" ? (
                              <span className="text-fg-muted"> · {member.status}</span>
                            ) : null}
                          </span>
                        )}
                      </td>
                      <td className="hidden whitespace-nowrap pr-4 text-small text-fg-muted md:table-cell">
                        <time dateTime={member.created_at}>{absoluteTime(member.created_at)}</time>
                      </td>
                      <td className="text-right">
                        {rule.ok ? (
                          <Button
                            variant="danger"
                            aria-label={`Remove ${name}`}
                            onClick={() => setRemoving(member)}
                          >
                            Remove
                          </Button>
                        ) : rule.why ? (
                          <span className="text-small text-fg-muted">{rule.why}</span>
                        ) : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {members.hasNextPage ? (
          <div className="mt-3">
            <Button
              variant="secondary"
              loading={members.isFetchingNextPage}
              onClick={() => void members.fetchNextPage()}
            >
              Load more
            </Button>
          </div>
        ) : null}
        {roles.isError ? (
          <p className="mt-3 text-small text-fg-muted">
            Roles couldn&apos;t be loaded, so role changes are unavailable right now.
          </p>
        ) : null}
      </Section>

      {canManage ? <Invitations /> : null}

      <ConfirmDialog
        open={roleChange !== null}
        onOpenChange={(open) => !open && setRoleChange(null)}
        title={`Change role to ${roleChange?.role ?? ""}?`}
        description={`${roleChange?.member.user.full_name || roleChange?.member.user.email} is currently ${roleChange?.member.role}. Their access changes immediately.`}
        confirmLabel="Change role"
        pending={changeRole.isPending}
        onConfirm={() => void confirmRole()}
      />
      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title={`Remove ${removing?.user.full_name || removing?.user.email}?`}
        description="They lose access to this workspace immediately. Documents they uploaded stay. API keys they created are revoked."
        confirmLabel="Remove member"
        tone="danger"
        pending={remove.isPending}
        onConfirm={() => void confirmRemove()}
      />
      {canManage ? (
        <InviteDialog
          open={inviteOpen}
          onOpenChange={setInviteOpen}
          roles={assignable.map((r) => r.name)}
        />
      ) : null}
    </div>
  );
}

function InviteDialog({
  open,
  onOpenChange,
  roles,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  roles: string[];
}) {
  const api = useApi();
  const invalidate = useInvalidateMembers();
  const [formError, setFormError] = useState<string | null>(null);
  // The one-time link, in component state only (never cached, stored or logged).
  const [link, setLink] = useState<{ url: string; email: string } | null>(null);
  const form = useForm<z.input<typeof inviteSchema>>({
    resolver: zodResolver(inviteSchema),
    defaultValues: { email: "", role: "" },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      const created = await createInvitation(api, values.email.trim(), values.role);
      setLink({
        url: `${window.location.origin}/invite?token=${encodeURIComponent(created.token)}`,
        email: created.invitation.email,
      });
      form.reset();
      onOpenChange(false);
      void invalidate();
    } catch (error) {
      if (isApiError(error) && error.fieldErrors?.email) {
        form.setError("email", { message: "Enter a valid email address." });
      }
      const conflict = isApiError(error) && error.status === 409 ? error.detail : undefined;
      setFormError(
        conflict === "This person is already a member" ||
          conflict === "A pending invitation already exists for this email"
          ? `${conflict}.`
          : isApiError(error) && error.status === 403
            ? "Your role can't invite with that role."
            : (policyDetail(error) ?? errorMessage(error)),
      );
    }
  });

  return (
    <>
      <Dialog open={open} onOpenChange={(next) => (isSubmitting ? undefined : onOpenChange(next))}>
        <DialogContent width="form">
          <DialogHeader>
            <DialogTitle>Invite a member</DialogTitle>
            <DialogDescription>
              Orbyte creates an invitation link for you to share. It does not send an email.
            </DialogDescription>
          </DialogHeader>
          <form noValidate onSubmit={onSubmit} className="flex flex-col gap-4">
            <Field id="invite-email" label="Email" error={errors.email?.message}>
              {(a11y) => (
                <Input {...a11y} type="email" autoComplete="off" {...form.register("email")} />
              )}
            </Field>
            <Field
              id="invite-role"
              label="Role"
              error={errors.role?.message}
              hint="You can invite with roles at or below your own."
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
                Create invitation
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <OneTimeSecretDialog
        open={link !== null}
        title="Share this invitation link"
        description={
          <>
            Send this link to <span className="font-medium text-fg">{link?.email}</span> yourself.
            Orbyte didn&apos;t email it. Anyone with the link can join with that email&apos;s
            invitation until it expires or is revoked.
          </>
        }
        label="Invitation link"
        value={link?.url ?? ""}
        onClose={() => setLink(null)}
      />
    </>
  );
}

function Invitations() {
  const toast = useToast();
  const report = useReportError();
  const [status, setStatus] = useState<InvitationStatusFilter>("pending");
  const invitations = useInvitations(status);
  const directory = useMemberDirectory();
  const revoke = useRevokeInvitation();
  const [revoking, setRevoking] = useState<InvitationOut | null>(null);
  const items = invitations.data?.pages.flatMap((p) => p.items) ?? [];

  const confirmRevoke = async () => {
    if (!revoking) return;
    const invitation = revoking;
    try {
      await revoke.mutateAsync(invitation.id);
      toast({ title: `Invitation for ${invitation.email} revoked.`, tone: "success" });
    } catch (error) {
      report("Couldn't revoke the invitation", error, {
        404: "That invitation no longer exists.",
        409: "That invitation was already accepted.",
      });
    } finally {
      setRevoking(null);
    }
  };

  return (
    <Section
      wide
      id="invitations-heading"
      title="Invitations"
      description="Links you created for people to join. The link itself is shown only once, when it is created."
    >
      <label className="mb-3 flex items-center gap-2 text-small text-fg-muted">
        Show
        <select
          className={selectClass}
          value={status}
          onChange={(event) => setStatus(event.target.value as InvitationStatusFilter)}
        >
          <option value="pending">Pending</option>
          <option value="accepted">Accepted</option>
          <option value="expired">Expired</option>
          <option value="revoked">Revoked</option>
        </select>
      </label>
      {invitations.isPending ? (
        <Rows label="Loading invitations" />
      ) : invitations.isError && !invitations.data ? (
        <ErrorState
          title="Couldn't load invitations"
          error={invitations.error}
          onRetry={() => void invitations.refetch()}
        />
      ) : items.length === 0 ? (
        <p className="text-body text-fg-muted">No {status} invitations.</p>
      ) : (
        <ul aria-label={`${status} invitations`} className="flex flex-col">
          {items.map((invitation) => {
            const inviter = directory.get(invitation.invited_by);
            return (
              <li
                key={invitation.id}
                className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border py-2 last:border-b-0"
              >
                <div className="min-w-0 flex-1 basis-56">
                  <p className="truncate font-medium text-fg">{invitation.email}</p>
                  <p className="text-small text-fg-muted">
                    {invitation.role} · invited by{" "}
                    {inviter ? inviter.full_name || inviter.email : "a former member"} ·{" "}
                    {relativeTime(invitation.created_at)}
                  </p>
                </div>
                <Badge tone={INVITATION_TONE[invitation.status] ?? "neutral"}>
                  {invitation.status}
                </Badge>
                <span className="text-small text-fg-muted">
                  {invitation.status === "pending"
                    ? `Expires ${absoluteTime(invitation.expires_at)}`
                    : invitation.status === "accepted" && invitation.accepted_at
                      ? `Accepted ${absoluteTime(invitation.accepted_at)}`
                      : invitation.status === "revoked" && invitation.revoked_at
                        ? `Revoked ${absoluteTime(invitation.revoked_at)}`
                        : `Expired ${absoluteTime(invitation.expires_at)}`}
                </span>
                {invitation.status === "pending" ? (
                  <Button
                    variant="danger"
                    aria-label={`Revoke invitation for ${invitation.email}`}
                    onClick={() => setRevoking(invitation)}
                  >
                    Revoke
                  </Button>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
      {invitations.hasNextPage ? (
        <div className="mt-3">
          <Button
            variant="secondary"
            loading={invitations.isFetchingNextPage}
            onClick={() => void invitations.fetchNextPage()}
          >
            Load more
          </Button>
        </div>
      ) : null}
      <ConfirmDialog
        open={revoking !== null}
        onOpenChange={(open) => !open && setRevoking(null)}
        title={`Revoke the invitation for ${revoking?.email ?? ""}?`}
        description="The link stops working immediately. You can invite them again later."
        confirmLabel="Revoke invitation"
        tone="danger"
        pending={revoke.isPending}
        onConfirm={() => void confirmRevoke()}
      />
    </Section>
  );
}
