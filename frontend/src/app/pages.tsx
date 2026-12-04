/**
 * Route-level code splitting (G2.19). Each feature loads when its route is first rendered, so the
 * initial download is the session runtime and the shell only.
 *
 * - React Router wraps navigation in a transition, so the page being left stays on screen until
 *   the next chunk has loaded: no blank frame and no layout shift between pages.
 * - On the first render of a deep link the nearest <Suspense> shows a fallback (PageFallback).
 * - `preloadPage` warms a chunk on hover or keyboard focus of a navigation link.
 * - A chunk that fails to load (offline, or a release replaced the hashed file) rejects and is
 *   handled by the route error boundary, which offers a reload.
 */
import { lazy, type ComponentType } from "react";

const loaders = {
  marketing: () => import("@/features/marketing/LandingPage"),
  auth: () => import("@/features/auth/routes"),
  overview: () => import("@/features/overview/OverviewPage"),
  ask: () => import("@/features/ask/AskPage"),
  knowledge: () => import("@/features/knowledge/routes"),
  activity: () => import("@/features/activity/ActivityPage"),
  agents: () => import("@/features/agents/routes"),
  developer: () => import("@/features/developer/DeveloperPage"),
  settings: () => import("@/features/settings/routes"),
  members: () => import("@/features/settings/MembersSection"),
  apiKeys: () => import("@/features/settings/ApiKeysSection"),
  commandMenu: () => import("./shell/CommandMenu"),
} as const;

export type PageChunk = keyof typeof loaders;

/** Start downloading a chunk without rendering it. Failures surface when the page renders. */
export function preloadPage(chunk: PageChunk): void {
  void loaders[chunk]().catch(() => undefined);
}

function page<M, K extends keyof M>(load: () => Promise<M>, name: K) {
  return lazy(async () => ({ default: (await load())[name] as ComponentType }));
}

export const LandingPage = page(loaders.marketing, "LandingPage");

export const LoginPage = page(loaders.auth, "LoginPage");
export const SignupPage = page(loaders.auth, "SignupPage");
export const InvitePage = page(loaders.auth, "InvitePage");
export const ForgotPasswordPage = page(loaders.auth, "ForgotPasswordPage");

export const OverviewPage = page(loaders.overview, "OverviewPage");
export const AskPage = page(loaders.ask, "AskPage");

export const KnowledgeLayout = page(loaders.knowledge, "KnowledgeLayout");
export const DocumentsTab = page(loaders.knowledge, "DocumentsTab");
export const ReviewTab = page(loaders.knowledge, "ReviewTab");

export const ActivityPage = page(loaders.activity, "ActivityPage");

export const AgentsLayout = page(loaders.agents, "AgentsLayout");
export const RunsTab = page(loaders.agents, "RunsTab");
export const ApprovalsTab = page(loaders.agents, "ApprovalsTab");
export const DefinitionsTab = page(loaders.agents, "DefinitionsTab");
export const RunDetailPage = page(loaders.agents, "RunDetailPage");

export const DeveloperPage = page(loaders.developer, "DeveloperPage");

export const SettingsLayout = page(loaders.settings, "SettingsLayout");
export const ProfileSection = page(loaders.settings, "ProfileSection");
export const SecuritySection = page(loaders.settings, "SecuritySection");
export const WorkspaceSection = page(loaders.settings, "WorkspaceSection");
export const ModelsSection = page(loaders.settings, "ModelsSection");
export const RetentionSection = page(loaders.settings, "RetentionSection");
export const MembersSection = page(loaders.members, "MembersSection");
export const ApiKeysSection = page(loaders.apiKeys, "ApiKeysSection");

export const CommandMenu = lazy(async () => ({
  default: (await loaders.commandMenu()).CommandMenu,
}));
