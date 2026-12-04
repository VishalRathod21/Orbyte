/**
 * Route tree (information-architecture.md, Routes). Every in-app route sits under /w/:slug.
 */
import { Suspense } from "react";
import { createBrowserRouter, Navigate, Outlet, useParams, type RouteObject } from "react-router";
import { SessionProvider } from "@/auth/SessionProvider";
import {
  ForbiddenPage,
  FullPageLoading,
  NotFoundPage,
  RouteErrorBoundary,
  SessionExpiredPage,
} from "./errors/SystemPages";
import {
  AnyPhase,
  PublicOnly,
  RequirePermission,
  RequireSession,
  HomeRoute,
  WorkspaceGate,
} from "./guards";
import {
  ActivityPage,
  AgentsLayout,
  ApiKeysSection,
  ApprovalsTab,
  DefinitionsTab,
  DeveloperPage,
  RunDetailPage,
  RunsTab,
  AskPage,
  DocumentsTab,
  ForgotPasswordPage,
  InvitePage,
  KnowledgeLayout,
  LandingPage,
  LoginPage,
  MembersSection,
  ModelsSection,
  RetentionSection,
  OverviewPage,
  ProfileSection,
  ReviewTab,
  SecuritySection,
  SettingsLayout,
  SignupPage,
  WorkspaceSection,
} from "./pages";
import { AppShell } from "./shell/AppShell";
import type { RouteHandle } from "./shell/Header";

function RootLayout() {
  return (
    <SessionProvider>
      {/* Signed-out pages are a lazy chunk; pages inside the shell have their own boundary. */}
      <Suspense fallback={<FullPageLoading />}>
        <Outlet />
      </Suspense>
    </SessionProvider>
  );
}

function WorkspaceRoot() {
  return (
    <WorkspaceGate>
      <AppShell />
    </WorkspaceGate>
  );
}

function ShellNotFound() {
  const { slug } = useParams();
  return <NotFoundPage inShell homeHref={`/w/${slug ?? ""}`} />;
}

const handle = (...crumbs: RouteHandle["crumbs"] & object): RouteHandle => ({ crumbs });

export const routes: RouteObject[] = [
  {
    element: <RootLayout />,
    errorElement: <RouteErrorBoundary />,
    children: [
      {
        index: true,
        element: (
          <HomeRoute>
            <LandingPage />
          </HomeRoute>
        ),
      },
      // The public page for everyone, signed in or not (it then offers "Open workspace").
      { path: "home", element: <LandingPage /> },
      {
        element: <PublicOnly />,
        children: [
          { path: "login", element: <LoginPage /> },
          { path: "signup", element: <SignupPage /> },
        ],
      },
      {
        element: <AnyPhase />,
        children: [
          { path: "invite", element: <InvitePage /> },
          { path: "forgot-password", element: <ForgotPasswordPage /> },
          { path: "session-expired", element: <SessionExpiredPage /> },
          { path: "403", element: <ForbiddenPage /> },
          { path: "404", element: <NotFoundPage /> },
        ],
      },
      {
        path: "w/:slug",
        element: <RequireSession />,
        children: [
          {
            element: <WorkspaceRoot />,
            children: [
              {
                index: true,
                element: <OverviewPage />,
                handle: handle({ label: "Overview" }),
              },
              { path: "ask", element: <AskPage />, handle: handle({ label: "Ask" }) },
              {
                path: "knowledge",
                element: <KnowledgeLayout />,
                children: [
                  {
                    index: true,
                    element: <DocumentsTab />,
                    handle: handle({ label: "Knowledge Base" }),
                  },
                  {
                    path: "review",
                    element: (
                      <RequirePermission permission="tenant:update">
                        <ReviewTab />
                      </RequirePermission>
                    ),
                    handle: handle(
                      { label: "Knowledge Base", to: "knowledge" },
                      { label: "Review" },
                    ),
                  },
                  {
                    // The detail panel opens over the list; Back closes it.
                    path: ":documentId",
                    element: <DocumentsTab />,
                    handle: handle({ label: "Knowledge Base" }),
                  },
                ],
              },
              {
                path: "agents",
                element: (
                  <RequirePermission permission="agents:read">
                    <AgentsLayout />
                  </RequirePermission>
                ),
                children: [
                  { index: true, element: <RunsTab />, handle: handle({ label: "Agents" }) },
                  {
                    path: "runs/:runId",
                    element: <RunDetailPage />,
                    handle: handle({ label: "Agents", to: "agents" }, { label: "Run" }),
                  },
                  {
                    path: "approvals",
                    element: (
                      <RequirePermission permission="approvals:decide">
                        <ApprovalsTab />
                      </RequirePermission>
                    ),
                    handle: handle({ label: "Agents", to: "agents" }, { label: "Approvals" }),
                  },
                  {
                    path: "definitions",
                    element: <DefinitionsTab />,
                    handle: handle({ label: "Agents", to: "agents" }, { label: "Agents" }),
                  },
                ],
              },
              {
                path: "developer",
                element: <DeveloperPage />,
                handle: handle({ label: "Developer" }),
              },
              {
                path: "activity",
                element: (
                  <RequirePermission permission="audit:read">
                    <ActivityPage />
                  </RequirePermission>
                ),
                handle: handle({ label: "Activity" }),
              },
              {
                path: "settings",
                element: <SettingsLayout />,
                children: [
                  { index: true, element: <Navigate to="profile" replace /> },
                  {
                    path: "profile",
                    element: <ProfileSection />,
                    handle: handle({ label: "Settings", to: "settings" }, { label: "Profile" }),
                  },
                  {
                    path: "security",
                    element: <SecuritySection />,
                    handle: handle(
                      { label: "Settings", to: "settings" },
                      { label: "Password & security" },
                    ),
                  },
                  {
                    path: "workspace",
                    element: (
                      <RequirePermission permission="tenant:read">
                        <WorkspaceSection />
                      </RequirePermission>
                    ),
                    handle: handle({ label: "Settings", to: "settings" }, { label: "Workspace" }),
                  },
                  {
                    path: "members",
                    element: (
                      <RequirePermission permission="members:read">
                        <MembersSection />
                      </RequirePermission>
                    ),
                    handle: handle({ label: "Settings", to: "settings" }, { label: "Members" }),
                  },
                  {
                    path: "api-keys",
                    element: (
                      <RequirePermission permission="apikeys:manage">
                        <ApiKeysSection />
                      </RequirePermission>
                    ),
                    handle: handle({ label: "Settings", to: "settings" }, { label: "API keys" }),
                  },
                  {
                    path: "data-retention",
                    element: (
                      <RequirePermission permission="tenant:read">
                        <RetentionSection />
                      </RequirePermission>
                    ),
                    handle: handle(
                      { label: "Settings", to: "settings" },
                      { label: "Data retention" },
                    ),
                  },
                  {
                    path: "models",
                    element: (
                      <RequirePermission permission="gateway:use">
                        <ModelsSection />
                      </RequirePermission>
                    ),
                    handle: handle({ label: "Settings", to: "settings" }, { label: "Models" }),
                  },
                ],
              },
              {
                path: "*",
                element: <ShellNotFound />,
                handle: handle({ label: "Not found" }),
              },
            ],
          },
        ],
      },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
];

export function createAppRouter() {
  return createBrowserRouter(routes);
}
