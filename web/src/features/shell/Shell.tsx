import { NavLink, Outlet, useLocation } from "react-router";
import { useEffect, useRef } from "react";
import { usePreferences, usePublicBranding } from "@/api/queries";
import type { Me } from "@/api/types";
import { BrandMark } from "@/components/BrandMark";
import { applyBranding, applyTheme, forgetWorkspace, storedTheme } from "@/lib/appearance";
import { StatusArea } from "@/features/status/StatusArea";
import { UserMenu } from "./UserMenu";

const DESTINATIONS = [
  { to: "/live", label: "Live", admin: false },
  { to: "/playback", label: "Playback", admin: false },
  { to: "/insights", label: "Insights", admin: false },
  { to: "/digests", label: "Digests", admin: false },
  { to: "/cameras", label: "Cameras", admin: false },
  { to: "/settings", label: "Settings", admin: true },
];

export function Shell({ me }: { me: Me }) {
  const branding = usePublicBranding();
  const preferences = usePreferences(true);
  const location = useLocation();
  const theme = preferences.data?.theme ?? storedTheme();
  const workspace = DESTINATIONS.find(destination => location.pathname.startsWith(destination.to))?.label;

  const header = useRef<HTMLElement>(null);

  useEffect(() => applyTheme(theme), [theme]);
  // Overlays start below the header; on phones it wraps onto more rows, so publish its real height.
  useEffect(() => {
    const element = header.current;
    if (!element) return;
    const publish = () => document.documentElement.style.setProperty("--n-header-actual", `${Math.ceil(element.getBoundingClientRect().height)}px`);
    publish();
    const observer = new ResizeObserver(publish);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    if (branding.data) applyBranding(branding.data, workspace);
  }, [branding.data, workspace]);
  useEffect(() => forgetWorkspace, []);
  // On a phone the workspaces do not all fit and the row scrolls: the one that is open is brought into view, and the row's edges fade
  // where more is hidden ("Cameras" and "Settings" were off the screen with nothing to say so, #739).
  const nav = useRef<HTMLElement>(null);
  useEffect(() => {
    const row = nav.current;
    if (!row) return;
    row.querySelector<HTMLElement>('[aria-current="page"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
    const mark = () => {
      row.dataset.more = `${row.scrollLeft > 2 ? "left" : ""}${row.scrollLeft + row.clientWidth < row.scrollWidth - 2 ? "right" : ""}`;
    };
    mark();
    row.addEventListener("scroll", mark, { passive: true });
    const observer = new ResizeObserver(mark);
    observer.observe(row);
    return () => { row.removeEventListener("scroll", mark); observer.disconnect(); };
  }, [workspace]);

  const destinations = DESTINATIONS.filter(destination => !destination.admin || me.role === "administrator");
  return (
    <div className="shell">
      <header className="shell-header" ref={header}>
        <a className="shell-brand" href="#main" aria-label="Skip to workspace">
          <BrandMark branding={branding.data} />
          <span className="shell-app-name">{branding.data?.app_name ?? "Workplace NVR"}</span>
        </a>
        <nav className="shell-nav" aria-label="Workspaces" ref={nav}>
          {destinations.map(destination => (
            <NavLink key={destination.to} to={destination.to} className="shell-nav-link">
              {destination.label}
            </NavLink>
          ))}
        </nav>
        <StatusArea />
        <UserMenu me={me} theme={theme} />
      </header>
      <main id="main" className="shell-main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
