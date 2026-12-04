"""Conversations: saved, private, ordered question-and-answer history (Phase 3, ADR-0042).

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-28

Migrations 0001-0021 are untouched. Two tables:

**conversations** (one row per conversation). Owned by **one user** of one workspace. Row-level
security confines every statement to the context's tenant *and* the context's user, so another
member, an admin, an API key or a task sees nothing; there is no sharing. The runtime role may
update only the title, ``updated_at``, the soft-deletion stamp and the *turn lease*. Deletion is
soft and final (a deleted row can't change again).

The **turn lease** (``turn_id``, ``turn_expires_at``) makes "one answer at a time per
conversation" a database fact: a new turn may start only when no lease is held or the held one
has expired (a crashed process cannot block a conversation for longer than the lease). The guard
trigger enforces it, so two concurrent questions can never both start a turn.

**conversation_messages** (append-only). ``seq`` is assigned by the database (trigger) as one more
than the conversation's last message, under the conversation row's lock, so the order is total
and gap-free whatever the application does. A message cannot be updated, deleted or truncated.
Assistant messages carry the answer status, the citation metadata (document and chunk ids,
offsets, scores; no document text beyond what the answer itself quotes) and the usage event id.
A message can only be added to a live conversation of its own tenant and user, and an assistant
message only by the turn that holds the lease.

Downgrade drops both tables and loses every conversation.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT = "public.nexus_ctx_tenant()"
_USER = "public.nexus_ctx_user()"

_CONVERSATIONS = """
CREATE TABLE public.conversations (
    id               uuid PRIMARY KEY,
    tenant_id        uuid NOT NULL REFERENCES public.tenants (id),
    user_id          uuid NOT NULL REFERENCES public.users (id),
    title            text NOT NULL CHECK (
        char_length(title) BETWEEN 1 AND 200 AND title = btrim(title)
        AND title !~ '[[:cntrl:]]'
    ),
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    deleted_at       timestamptz NULL,
    turn_id          uuid NULL,
    turn_expires_at  timestamptz NULL,
    CONSTRAINT uq_conversations_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT ck_conversations_turn CHECK ((turn_id IS NULL) = (turn_expires_at IS NULL))
)
"""

_MESSAGES = """
CREATE TABLE public.conversation_messages (
    id                uuid PRIMARY KEY,
    tenant_id         uuid NOT NULL,
    conversation_id   uuid NOT NULL,
    seq               integer NOT NULL CHECK (seq BETWEEN 1 AND 100000),
    role              text NOT NULL CHECK (role IN ('user', 'assistant')),
    content           text NOT NULL CHECK (char_length(content) <= 100000),
    status            text NULL CHECK (status IN (
        'answered', 'insufficient_evidence', 'no_evidence', 'not_generated', 'failed',
        'cancelled')),
    reason            text NULL CHECK (reason ~ '^[a-z][a-z0-9_]{0,63}$'),
    model_alias       text NULL CHECK (model_alias ~ '^[a-z][a-z0-9-]{0,63}$'),
    usage_event_id    uuid NULL,
    citations         jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(citations) = 'array' AND octet_length(citations::text) <= 200000),
    unsupported       jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(unsupported) = 'array' AND octet_length(unsupported::text) <= 50000),
    turn_id           uuid NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_conversation_messages_seq UNIQUE (conversation_id, seq),
    CONSTRAINT fk_conversation_messages_conversation FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES public.conversations (tenant_id, id),
    -- A user message has no answer fields; an assistant message always has a status.
    CONSTRAINT ck_conversation_messages_shape CHECK (
        (role = 'user' AND status IS NULL AND reason IS NULL AND model_alias IS NULL
            AND usage_event_id IS NULL AND citations = '[]'::jsonb
            AND unsupported = '[]'::jsonb AND char_length(content) >= 1)
        OR (role = 'assistant' AND status IS NOT NULL)
    )
)
"""

_INDEXES = [
    "CREATE INDEX ix_conversations_owner ON public.conversations "
    "(tenant_id, user_id, updated_at DESC, id DESC) WHERE deleted_at IS NULL",
]

_POLICIES = [
    f"""CREATE POLICY conversations_app_owner ON public.conversations FOR ALL TO nexus_app
    USING (tenant_id = {_TENANT} AND user_id = {_USER})
    WITH CHECK (tenant_id = {_TENANT} AND user_id = {_USER})""",
    f"""CREATE POLICY conversation_messages_app_owner ON public.conversation_messages
    FOR ALL TO nexus_app USING (
        tenant_id = {_TENANT} AND EXISTS (
            SELECT 1 FROM public.conversations c WHERE c.tenant_id = conversation_messages.tenant_id
            AND c.id = conversation_messages.conversation_id AND c.user_id = {_USER}))
    WITH CHECK (
        tenant_id = {_TENANT} AND EXISTS (
            SELECT 1 FROM public.conversations c WHERE c.tenant_id = conversation_messages.tenant_id
            AND c.id = conversation_messages.conversation_id AND c.user_id = {_USER}))""",
]

_GUARD = """
CREATE FUNCTION public.nexus_conversation_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.deleted_at IS NOT NULL OR NEW.turn_id IS NOT NULL THEN
            RAISE EXCEPTION 'a conversation starts live and idle' USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.user_id, NEW.created_at)
       IS DISTINCT FROM (OLD.id, OLD.tenant_id, OLD.user_id, OLD.created_at) THEN
        RAISE EXCEPTION 'conversation identity is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'a deleted conversation cannot change' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- A new turn may start only when none is held or the held one has expired.
    IF NEW.turn_id IS NOT NULL AND NEW.turn_id IS DISTINCT FROM OLD.turn_id
       AND OLD.turn_id IS NOT NULL AND OLD.turn_expires_at > pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION 'another answer is in progress in this conversation'
            USING ERRCODE = 'lock_not_available';
    END IF;
    IF NEW.deleted_at IS NOT NULL THEN
        NEW.deleted_at := pg_catalog.clock_timestamp();
        NEW.turn_id := NULL;
        NEW.turn_expires_at := NULL;
    END IF;
    NEW.updated_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_SEQ = """
CREATE FUNCTION public.nexus_conversation_message_seq() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
DECLARE
    conv record;
BEGIN
    -- Lock the conversation: concurrent inserts into one conversation are serialized here.
    SELECT deleted_at, turn_id INTO conv FROM public.conversations
     WHERE tenant_id = NEW.tenant_id AND id = NEW.conversation_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'conversation not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF conv.deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'the conversation is deleted' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.role = 'assistant' AND conv.turn_id IS DISTINCT FROM NEW.turn_id THEN
        RAISE EXCEPTION 'only the turn holding the lease may answer'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT COALESCE(max(seq), 0) + 1 INTO NEW.seq FROM public.conversation_messages
     WHERE tenant_id = NEW.tenant_id AND conversation_id = NEW.conversation_id;
    NEW.created_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_conversations_guard BEFORE INSERT OR UPDATE ON public.conversations "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_conversation_guard()",
    "CREATE TRIGGER trg_conversations_no_truncate BEFORE TRUNCATE ON public.conversations "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_conversation_messages_seq BEFORE INSERT "
    "ON public.conversation_messages FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_conversation_message_seq()",
    "CREATE TRIGGER trg_conversation_messages_immutable BEFORE UPDATE OR DELETE "
    "ON public.conversation_messages FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_conversation_messages_no_truncate BEFORE TRUNCATE "
    "ON public.conversation_messages FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    "REVOKE ALL ON public.conversations, public.conversation_messages "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_conversation_guard() FROM PUBLIC, nexus_app",
    "REVOKE ALL ON FUNCTION public.nexus_conversation_message_seq() FROM PUBLIC, nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, user_id, title) ON public.conversations TO nexus_app",
    "GRANT UPDATE (title, deleted_at, turn_id, turn_expires_at, updated_at) "
    "ON public.conversations TO nexus_app",
    "GRANT SELECT ON public.conversation_messages TO nexus_app",
    "GRANT INSERT (id, tenant_id, conversation_id, role, content, status, reason, model_alias, "
    "usage_event_id, citations, unsupported, turn_id) "
    "ON public.conversation_messages TO nexus_app",
]

_TABLES = ("conversations", "conversation_messages")


def upgrade() -> None:
    op.execute(_CONVERSATIONS)
    op.execute(_MESSAGES)
    for ddl in _INDEXES:
        op.execute(ddl)
    for table in _TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    op.execute(_GUARD)
    op.execute(_SEQ)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE public.conversation_messages")
    op.execute("DROP TABLE public.conversations")
    op.execute("DROP FUNCTION public.nexus_conversation_message_seq()")
    op.execute("DROP FUNCTION public.nexus_conversation_guard()")
