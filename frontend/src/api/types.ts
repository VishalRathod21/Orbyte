// Aliases over the generated OpenAPI types (src/api/schema.d.ts). Never hand-write a backend
// schema here: regenerate with `npm run openapi:types` after exporting openapi.json.
import type { components } from "./schema";

type Schemas = components["schemas"];

export type SessionResponse = Schemas["SessionResponse"];
export type RefreshResponse = Schemas["RefreshResponse"];
export type MeResponse = Schemas["MeResponse"];
export type TenantOut = Schemas["TenantOut"];
export type UsageSummary = Schemas["UsageSummary"];
export type UserOut = Schemas["UserOut"];
export type LoginRequest = Schemas["LoginRequest"];
export type SignupRequest = Schemas["SignupRequest"];
export type InvitationAcceptRequest = Schemas["InvitationAcceptRequest"];
export type SwitchTenantRequest = Schemas["SwitchTenantRequest"];
export type ValidationErrorItem = Schemas["ValidationError"];
export type ModelList = Schemas["ModelList"];
export type DocumentOut = Schemas["DocumentOut"];
export type DocumentPageOut = Schemas["DocumentPageOut"];
export type IngestionOut = Schemas["IngestionOut"];
export type TrustOut = Schemas["TrustOut"];
export type IndexStatusOut = Schemas["IndexStatusOut"];
export type ReindexOut = Schemas["ReindexOut"];
export type BulkReindexIn = Schemas["BulkReindexIn"];
export type BulkReindexOut = Schemas["BulkReindexOut"];
export type TrustReviewIn = Schemas["TrustReviewIn"];
export type AuditPageOut = Schemas["AuditPageOut"];
export type AuditEntryOut = Schemas["AuditEntryOut"];

export type IngestionStatus = IngestionOut["status"];
export type TrustLevel = TrustOut["level"];
/** Values accepted by `GET /v1/documents?trust=` (the four levels plus "unscreened"). */
export type TrustFilter = TrustLevel | "unscreened";
export type TrustDecision = TrustReviewIn["decision"];

export type QueryRequest = Schemas["QueryRequest"];
export type QueryResponse = Schemas["QueryResponse"];
export type AnswerOut = Schemas["AnswerOut"];
export type CitationOut = Schemas["CitationOut"];
export type GenerationOut = Schemas["GenerationOut"];
export type ModelOut = Schemas["ModelOut"];
export type AnswerStatus = AnswerOut["status"];

// Phase 3: saved conversations (ADR-0042).
export type ConversationOut = Schemas["ConversationOut"];
export type ConversationPage = Schemas["ConversationPageOut"];
export type ConversationDetail = Schemas["ConversationDetailOut"];
export type ConversationMessage = Schemas["ConversationMessageOut"];
export type StoredCitation = Schemas["StoredCitationOut"];
export type ConversationTurn = Schemas["TurnOut"];

export type TenantDetail = Schemas["TenantDetail"];
// Milestone 4.1: the workspace's retention policy.
export type RetentionOut = Schemas["RetentionOut"];
export type RetentionUpdate = Schemas["RetentionUpdate"];
export type TenantUpdateRequest = Schemas["TenantUpdateRequest"];
export type MemberOut = Schemas["MemberOut"];
export type MemberPage = Schemas["MemberPage"];
export type RoleOut = Schemas["RoleOut"];
export type InvitationOut = Schemas["InvitationOut"];
export type InvitationPage = Schemas["InvitationPage"];
export type InvitationCreated = Schemas["InvitationCreated"];
export type ApiKeyOut = Schemas["ApiKeyOut"];
export type ApiKeyPage = Schemas["ApiKeyPage"];
export type ApiKeyCreated = Schemas["ApiKeyCreated"];
export type PasswordChangeRequest = Schemas["PasswordChangeRequest"];

// Agents, runs, approvals, tools and provider health (ADR-0043..0047).
export type AgentOut = Schemas["AgentOut"];
export type AgentListOut = Schemas["AgentListOut"];
export type AgentRunOut = Schemas["nexus__modules__agents__router__RunOut"];
export type AgentRunPage = Schemas["RunPageOut"];
export type AgentRunEvents = Schemas["EventsOut"];
export type AgentRunEvent = Schemas["EventOut"];
export type ApprovalOut = Schemas["ApprovalOut"];
export type ApprovalListOut = Schemas["ApprovalListOut"];
export type ToolOut = Schemas["ToolOut"];
export type ToolListOut = Schemas["ToolListOut"];
export type ToolServerOut = Schemas["ServerOut"];
export type ToolServerListOut = Schemas["ServerListOut"];
export type ProviderOut = Schemas["ProviderOut"];
export type ProviderList = Schemas["ProviderList"];

/**
 * GET /v1/admin/overview has no response schema in the OpenAPI document. This mirrors the dict the
 * backend builds in backend/src/nexus/modules/admin/overview.py (counts only, never content).
 * Keep it in step with that file; every field is read defensively.
 */
export interface AdminOverview {
  members: { total: number; by_role: Record<string, number> };
  documents: { by_status: Record<string, number>; by_trust: Record<string, number> };
  agents: {
    total: number;
    enabled: number;
    runs_last_30_days: Record<string, number>;
    pending_approvals: number;
  };
  tools: { total: number; enabled: number; requires_approval: number };
  evaluations: { datasets: number; last_pass_rate: number | null };
  usage_last_30_days: UsageSummary["items"];
  policies: Record<string, unknown>;
}
