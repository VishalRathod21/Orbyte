/**
 * Navigation model (information-architecture.md). Items a user can never use are hidden; the
 * gate is the permission list from GET /v1/me. Assistants are absent until BD-4. Developer is
 * shown to everyone: each of its blocks names the permission it needs.
 */
import {
  Activity,
  Bot,
  Code2,
  Home,
  Library,
  MessageSquareText,
  Settings,
  type LucideIcon,
} from "lucide-react";
import type { Permission } from "@/auth/permissions";

export interface NavItem {
  id: "overview" | "ask" | "knowledge" | "agents" | "developer" | "activity" | "settings";
  label: string;
  /** Relative to /w/:slug ("" is the Overview). */
  path: string;
  icon: LucideIcon;
  /** Second key of the "g" shortcut. */
  key: string;
  permission?: Permission;
  /** Rendered after the separator. */
  secondary?: boolean;
}

/** The code chunk behind each item, warmed on hover or focus (src/app/pages.tsx). */
export const NAV_CHUNK = {
  overview: "overview",
  ask: "ask",
  knowledge: "knowledge",
  agents: "agents",
  developer: "developer",
  activity: "activity",
  settings: "settings",
} as const satisfies Record<NavItem["id"], string>;

export const NAV_ITEMS: readonly NavItem[] = [
  { id: "overview", label: "Overview", path: "", icon: Home, key: "o" },
  { id: "ask", label: "Ask", path: "ask", icon: MessageSquareText, key: "a" },
  { id: "knowledge", label: "Knowledge Base", path: "knowledge", icon: Library, key: "k" },
  {
    id: "agents",
    label: "Agents",
    path: "agents",
    icon: Bot,
    key: "r",
    permission: "agents:read",
  },
  {
    id: "activity",
    label: "Activity",
    path: "activity",
    icon: Activity,
    key: "y",
    permission: "audit:read",
  },
  {
    id: "developer",
    label: "Developer",
    path: "developer",
    icon: Code2,
    key: "d",
    secondary: true,
  },
  {
    id: "settings",
    label: "Settings",
    path: "settings",
    icon: Settings,
    key: "s",
    secondary: true,
  },
];

export interface SettingsSection {
  id: string;
  label: string;
  permission?: Permission;
}

export const SETTINGS_SECTIONS: readonly SettingsSection[] = [
  { id: "profile", label: "Profile" },
  { id: "security", label: "Password & security" },
  { id: "workspace", label: "Workspace", permission: "tenant:read" },
  { id: "data-retention", label: "Data retention", permission: "tenant:read" },
  { id: "members", label: "Members", permission: "members:read" },
  { id: "api-keys", label: "API keys", permission: "apikeys:manage" },
  { id: "models", label: "Models", permission: "gateway:use" },
];

export function visibleNav(can: (p: Permission) => boolean): NavItem[] {
  return NAV_ITEMS.filter((item) => !item.permission || can(item.permission));
}

export function visibleSettings(can: (p: Permission) => boolean): SettingsSection[] {
  return SETTINGS_SECTIONS.filter((s) => !s.permission || can(s.permission));
}

export function workspacePath(slug: string, path: string): string {
  return path ? `/w/${slug}/${path}` : `/w/${slug}`;
}
