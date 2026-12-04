/**
 * Query-key factory. Every workspace-scoped key starts with ["t", tenantId], so one workspace's
 * data can never be read from another's cache entry; the whole cache is also cleared whenever
 * the session changes (SessionProvider). Session-scoped keys start with ["session", sessionId].
 */
export const keys = {
  me: (sessionId: string) => ["session", sessionId, "me"] as const,
  tenant: (tenantId: string) => ["t", tenantId] as const,
  models: (tenantId: string) => ["t", tenantId, "llm", "models"] as const,
  conversations: (tenantId: string) => ["t", tenantId, "conversations"] as const,
  readiness: () => ["public", "readyz"] as const,
  /** Prefix of every document query of a workspace (lists, summary, details, index status). */
  documents: (tenantId: string) => ["t", tenantId, "documents"] as const,
  documentLists: (tenantId: string) => ["t", tenantId, "documents", "list"] as const,
  documentList: (tenantId: string, trust: string | null) =>
    ["t", tenantId, "documents", "list", { trust }] as const,
  documentSummary: (tenantId: string) => ["t", tenantId, "documents", "summary"] as const,
  document: (tenantId: string, id: string) => ["t", tenantId, "documents", "detail", id] as const,
  indexStatus: (tenantId: string, id: string) =>
    ["t", tenantId, "documents", "index-status", id] as const,
  recentActivity: (tenantId: string) => ["t", tenantId, "audit", "recent"] as const,
  /** Prefix of every audit query of a workspace. */
  audit: (tenantId: string) => ["t", tenantId, "audit"] as const,
  auditLog: (tenantId: string, filters: Record<string, string>) =>
    ["t", tenantId, "audit", "log", filters] as const,
  workspace: (tenantId: string) => ["t", tenantId, "tenant"] as const,
  retention: (tenantId: string) => ["t", tenantId, "retention"] as const,
  usage: (tenantId: string, days: number) => ["t", tenantId, "usage", days] as const,
  members: (tenantId: string) => ["t", tenantId, "members"] as const,
  memberList: (tenantId: string, status: string) =>
    ["t", tenantId, "members", "list", status] as const,
  roles: (tenantId: string) => ["t", tenantId, "roles"] as const,
  invitations: (tenantId: string) => ["t", tenantId, "invitations"] as const,
  invitationList: (tenantId: string, status: string) =>
    ["t", tenantId, "invitations", "list", status] as const,
  apiKeys: (tenantId: string) => ["t", tenantId, "api-keys"] as const,
  apiKeyList: (tenantId: string, status: string) =>
    ["t", tenantId, "api-keys", "list", status] as const,
  /** Prefix of every agent query of a workspace (definitions, runs, events). */
  agents: (tenantId: string) => ["t", tenantId, "agents"] as const,
  agentList: (tenantId: string) => ["t", tenantId, "agents", "definitions"] as const,
  agentRuns: (tenantId: string) => ["t", tenantId, "agents", "runs"] as const,
  agentRunEvents: (tenantId: string, runId: string) =>
    ["t", tenantId, "agents", "run", runId] as const,
  approvals: (tenantId: string) => ["t", tenantId, "approvals"] as const,
  approvalList: (tenantId: string, status: string) =>
    ["t", tenantId, "approvals", "list", status] as const,
  approval: (tenantId: string, approvalId: string) =>
    ["t", tenantId, "approvals", "one", approvalId] as const,
  tools: (tenantId: string) => ["t", tenantId, "tools"] as const,
  toolServers: (tenantId: string) => ["t", tenantId, "tools", "servers"] as const,
  providers: (tenantId: string) => ["t", tenantId, "llm", "providers"] as const,
  adminOverview: (tenantId: string) => ["t", tenantId, "admin", "overview"] as const,
};
