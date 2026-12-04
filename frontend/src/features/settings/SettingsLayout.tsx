/**
 * G Settings: a sub-navigation (200 px; a scrollable row on small screens) listing the sections
 * this role can open, and the active section. Sections are gated again by their routes, and the
 * backend authorizes every call.
 */
import { Suspense } from "react";
import { NavLink, Outlet } from "react-router";
import { PageFallback } from "@/app/shell/PageFallback";
import { visibleSettings } from "@/app/shell/nav";
import { useCurrentSession } from "@/auth/SessionProvider";
import { cn } from "@/lib/cn";

export function SettingsLayout() {
  const { me, can } = useCurrentSession();
  return (
    <div className="flex flex-col gap-x-12 gap-y-6 md:flex-row">
      <nav aria-label="Settings" className="md:w-[168px] md:shrink-0">
        <ul className="flex gap-4 overflow-x-auto md:flex-col md:gap-0.5">
          {visibleSettings(can).map((section) => (
            <li key={section.id}>
              <NavLink
                to={`/w/${me.tenant.slug}/settings/${section.id}`}
                className={({ isActive }) =>
                  cn(
                    "flex h-8 items-center whitespace-nowrap border-b-2 px-0.5 text-body transition-colors md:border-b-0 md:border-l-2 md:px-3",
                    isActive
                      ? "border-accent font-medium text-fg"
                      : "border-transparent text-fg-muted hover:text-fg",
                  )
                }
              >
                {section.label}
              </NavLink>
            </li>
          ))}
        </ul>
      </nav>
      <div className="min-w-0 flex-1">
        <Suspense fallback={<PageFallback label="Loading settings" />}>
          <Outlet />
        </Suspense>
      </div>
    </div>
  );
}
