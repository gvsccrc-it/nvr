import { keepPreviousData, useMutation, useQuery, useQueryClient, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { api, ApiError } from "./client";
import { forgetThisDevice } from "@/features/alarms/pushDevice";
import { isNativeApp } from "@/native/platform";
import { disableNativePush } from "@/native/push";
import { forgetThisPhone, resumeFromSecureStorage } from "@/native/session";
import type { Lens } from "@/features/dewarp/geometry";
import type { Branding, MfaChallenge, Camera, CameraGroup, DisplaySettings, ExportJob, ExportLimits, ExportRequest, Incident, LiveWorkspaceState, Me, PlaybackTimeline, RedactionEdit, RedactionReview, SavedView, ThemePreference } from "./types";
import { formatSiteDateTime } from "@/lib/zonedTime";
import { OFF_RECHECK_MS, pollEvery } from "./polling";

export const keys = {
  setup: ["setup"] as const,
  me: ["me"] as const,
  oidc: ["oidc"] as const,
  branding: ["branding"] as const,
  preferences: ["preferences"] as const,
  cameras: ["cameras"] as const,
  incidents: ["incidents", "open"] as const,
  exports: ["exports"] as const,
};

export function useSetupStatus() {
  return useQuery({
    queryKey: keys.setup,
    queryFn: ({ signal }) => api<{ setup_required: boolean }>("/api/setup/status", { signal, quietUnauthorized: true }),
    staleTime: Infinity,
  });
}

export function useMe(enabled = true) {
  return useQuery({
    queryKey: keys.me,
    enabled,
    queryFn: async ({ signal }) => {
      try {
        return await api<Me>("/api/auth/me", { signal, quietUnauthorized: true });
      } catch (error) {
        if (error instanceof ApiError && error.unauthorized) {
          // The app signs back in with the secret in the phone's secure storage (the lock has already been passed to get here).
          if (isNativeApp() && (await resumeFromSecureStorage())) return api<Me>("/api/auth/me", { signal, quietUnauthorized: true }).catch(() => null);
          return null;
        }
        throw error;
      }
    },
    staleTime: 60_000,
  });
}

export function useOidcStatus() {
  return useQuery({
    queryKey: keys.oidc,
    queryFn: ({ signal }) => api<{ enabled: boolean }>("/api/auth/oidc/status", { signal, quietUnauthorized: true }),
    staleTime: Infinity,
  });
}

export function usePublicBranding() {
  return useQuery({
    queryKey: keys.branding,
    queryFn: ({ signal }) => api<Branding>("/api/public/branding", { signal, quietUnauthorized: true }),
    staleTime: 5 * 60_000,
  });
}

export interface Preferences { theme: ThemePreference; live_alarm_pop_in: boolean }

export function usePreferences(enabled: boolean) {
  return useQuery({
    queryKey: keys.preferences,
    enabled,
    queryFn: ({ signal }) => api<Preferences>("/api/me/preferences", { signal }),
    staleTime: Infinity,
  });
}

export function useSavePreferences() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (changes: Partial<Preferences>) => api<Preferences>("/api/me/preferences", { method: "PUT", body: changes }),
    onSuccess: preferences => client.setQueryData(keys.preferences, preferences),
  });
}

export function useSignIn() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (credentials: { username: string; password: string }) =>
      api<Me | MfaChallenge>("/api/auth/login", { method: "POST", body: credentials, quietUnauthorized: true }),
    // A second factor still owed is not a session yet.
    onSuccess: result => (("mfa_required" in result) ? undefined : client.invalidateQueries()),
  });
}

export function useCreateAdministrator() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (credentials: { username: string; password: string; setup_code: string }) =>
      api<Me>("/api/setup/admin", { method: "POST", body: credentials, quietUnauthorized: true }),
    onSuccess: () => client.invalidateQueries(),
  });
}

/** Drop everything the interface fetched for a session, keeping only what a sign-in screen needs and marking the session gone: on signing
 *  out and when a session expires alike. An expiry used to clear only the session, so the next person to sign in on the same tab was drawn
 *  the previous person's cached cameras, alarms and exports first (#538). */
export function dropSessionData(client: QueryClient, session: QueryKey = keys.me, keep: readonly unknown[] = [keys.setup[0], keys.branding[0], keys.oidc[0]]) {
  const kept = new Set<unknown>([...keep, session[0]]);
  client.removeQueries({ predicate: query => !kept.has(query.queryKey[0]) });
  client.setQueryData(session, null);
}

export function useSignOut() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      // A shared device should stop getting the previous person's alarms; never let this block signing out.
      await forgetThisDevice().catch(() => undefined);
      if (isNativeApp()) await Promise.all([disableNativePush().catch(() => undefined), forgetThisPhone().catch(() => undefined)]);
      return api<void>("/api/auth/logout", { method: "POST" });
    },
    onSettled: () => dropSessionData(client),
  });
}

const STATUS_REFRESH_MS = 15_000;

export function useCameras(enabled = true) {
  return useQuery({
    queryKey: keys.cameras,
    enabled,
    queryFn: ({ signal }) => api<{ cameras: Camera[] }>("/api/cameras", { signal }).then(result => result.cameras),
    refetchInterval: pollEvery(STATUS_REFRESH_MS),
  });
}

export function useOpenIncidents(enabled = true) {
  return useQuery({
    queryKey: keys.incidents,
    enabled,
    // Active and acknowledged together, newest first: one request, not two (#536)
    queryFn: ({ signal }) => api<{ incidents: Incident[] }>("/api/incidents?state=open", { signal }).then(result => result.incidents),
    refetchInterval: pollEvery(STATUS_REFRESH_MS),
  });
}

export function useAcknowledgeIncident() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api<Incident>(`/api/incidents/${encodeURIComponent(id)}/acknowledge`, { method: "POST" }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.incidents }),
  });
}

/** A break in a camera's signed footage is acknowledged with a note, by an administrator, which recovers its incident (#507). */
export function useAcknowledgeChainBreak() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ breakId, note }: { breakId: string; note: string }) =>
      api<unknown>(`/api/footage/chain-breaks/${encodeURIComponent(breakId)}/acknowledge`, { method: "POST", body: { note } }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.incidents }),
  });
}

export function useExportJobs(enabled = true) {
  return useQuery({
    queryKey: keys.exports,
    enabled,
    queryFn: ({ signal }) => api<{ exports: ExportJob[] }>("/api/exports", { signal }).then(result => result.exports),
    // Follow progress closely while work is queued or running.
    refetchInterval: query => pollEvery(query.state.data?.some(job => job.status === "queued" || job.status === "running") ? 2_000 : STATUS_REFRESH_MS)(query),
  });
}

/** The export queue's limits as they apply to this person (#504). */
export function useExportLimits() {
  return useQuery({
    queryKey: [...keys.exports, "limits"],
    queryFn: ({ signal }) => api<ExportLimits>("/api/exports/limits", { signal }),
    refetchInterval: pollEvery(STATUS_REFRESH_MS),
  });
}

function useExportAction<T>(run: (value: T) => Promise<ExportJob>) {
  const client = useQueryClient();
  return useMutation({ mutationFn: run, onSuccess: () => client.invalidateQueries({ queryKey: keys.exports }) });
}

export const useCreateExport = () => useExportAction((request: ExportRequest) => api<ExportJob>("/api/exports", { method: "POST", body: request }));
export const useCancelExport = () => useExportAction((id: string) => api<ExportJob>(`/api/exports/${encodeURIComponent(id)}/cancel`, { method: "POST" }));
export const useRetryExport = () => useExportAction((id: string) => api<ExportJob>(`/api/exports/${encodeURIComponent(id)}/retry`, { method: "POST" }));

/** Which kinds of blur the installed detection models can find (none when no model is installed). */
export function useRedactionKinds(enabled = true) {
  return useQuery({
    queryKey: ["redaction", "models"] as const,
    enabled,
    queryFn: ({ signal }) => api<{ kinds: ("faces" | "plates")[] }>("/api/redaction/models", { signal }).then(result => result.kinds),
    staleTime: 60_000,
  });
}

export function useRedactionReview(id: string | null) {
  return useQuery({
    queryKey: ["redaction", "review", id] as const,
    enabled: id !== null,
    queryFn: ({ signal }) => api<RedactionReview>(`/api/redaction/reviews/${encodeURIComponent(id ?? "")}`, { signal }),
    refetchInterval: query => (query.state.data && (query.state.data.state === "queued" || query.state.data.state === "analysing") ? 1_500 : false),
  });
}

export function useStartRedactionReview() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (request: { camera_ids: string[]; start: string; end: string; kinds: ("faces" | "plates")[] }) =>
      api<RedactionReview>("/api/redaction/reviews", { method: "POST", body: request }),
    onSuccess: review => client.setQueryData(["redaction", "review", review.id], review),
  });
}

export function useChangeRedactionReview(id: string) {
  const client = useQueryClient();
  const store = (review: RedactionReview) => client.setQueryData(["redaction", "review", id], review);
  const path = `/api/redaction/reviews/${encodeURIComponent(id)}`;
  return {
    edit: useMutation({ mutationFn: (edit: RedactionEdit) => api<RedactionReview>(path, { method: "PATCH", body: edit }), onSuccess: store }),
    confirm: useMutation({ mutationFn: () => api<RedactionReview>(`${path}/confirm`, { method: "POST" }), onSuccess: store }),
  };
}

export const viewKeys = {
  views: ["live", "views"] as const,
  groups: ["camera-groups"] as const,
  workspace: ["live", "workspace"] as const,
};

/**
 * The saved views. `refreshMs` fetches them again that often, for a screen nobody touches (a video wall): a view an administrator
 * changed reaches it, and a fetch that failed is tried again, sooner, without a reload.
 */
export function useLiveViews(refreshMs?: number) {
  return useQuery({
    queryKey: viewKeys.views,
    queryFn: async ({ signal }) => {
      const result = await api<{ layouts: SavedView[]; shared_views: SavedView[] }>("/api/live/views", { signal });
      return [...result.shared_views, ...result.layouts];
    },
    refetchInterval: refreshMs ? query => (query.state.status === "error" ? Math.min(refreshMs, 5_000) : refreshMs) : false,
    refetchIntervalInBackground: Boolean(refreshMs),
  });
}

export function useCameraGroups() {
  return useQuery({
    queryKey: viewKeys.groups,
    queryFn: ({ signal }) => api<{ groups: CameraGroup[] }>("/api/camera-groups", { signal }).then(result => result.groups),
  });
}

export function useSaveView() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ name, scope, layout }: { name: string; scope: SavedView["scope"]; layout: Omit<SavedView, "name" | "scope"> }) =>
      api(`/api/live/${scope === "shared" ? "shared-layouts" : "layouts"}/${encodeURIComponent(name)}`, { method: "PUT", body: layout }),
    onSuccess: () => client.invalidateQueries({ queryKey: viewKeys.views }),
  });
}

export function useDeleteView() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ name, scope }: { name: string; scope: SavedView["scope"] }) =>
      api<void>(`/api/live/${scope === "shared" ? "shared-layouts" : "layouts"}/${encodeURIComponent(name)}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: viewKeys.views }),
  });
}

/** The lens of every fisheye camera this person may see, by camera id: what lets Live dewarp it. */
export function useLenses() {
  return useQuery({
    queryKey: ["cameras", "lenses"] as const,
    queryFn: ({ signal }) => api<{ lenses: Record<string, Lens> }>("/api/cameras/lenses", { signal }).then(result => result.lenses),
    staleTime: 60_000,
  });
}

export function fetchLiveWorkspace(signal?: AbortSignal) {
  return api<LiveWorkspaceState>("/api/live/workspace", { signal });
}

export function saveLiveWorkspace(state: Omit<LiveWorkspaceState, "camera_ids"> & { camera_ids: string[] }) {
  return api<LiveWorkspaceState>("/api/live/workspace", { method: "PUT", body: state });
}

export function useDisplaySettings() {
  return useQuery({
    queryKey: ["settings", "display"] as const,
    queryFn: ({ signal }) => api<DisplaySettings>("/api/settings/display", { signal }),
    staleTime: 60_000,
  });
}

/** A stored time written as the site writes its dates and times (Settings, General), for pages that are not Playback. Several pages used the
 * browser's own format, so one site showed three styles of date (#741). Until the settings have loaded it is the browser's format. */
export function useSiteDateTime(): (iso: string, seconds?: boolean) => string {
  const display = useDisplaySettings().data;
  return (iso, seconds = false) => (display ? formatSiteDateTime(Date.parse(iso), display, seconds) : new Date(iso).toLocaleString());
}

/**
 * The aligned timeline for a search. Changing the cameras keeps showing the previous
 * result until the new one arrives, so adding a camera never blanks the investigation.
 */
export function usePlaybackTimeline(cameraIds: string[], range: { start: string; end: string } | null) {
  return useQuery({
    queryKey: ["playback", "timeline", range?.start, range?.end, cameraIds] as const,
    enabled: Boolean(range && cameraIds.length),
    queryFn: ({ signal }) => api<PlaybackTimeline>("/api/playback/timeline", {
      method: "POST", signal, body: { camera_ids: cameraIds, start: range!.start, end: range!.end },
    }),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  });
}

export interface ConsoleSite { id: string; name: string; state: "ok" | "unreachable" | "refused" | "disabled"; last_contact_at: string | null; last_error: string | null; camera_count: number | null; open_alarms: number | null }

/** Whether this NVR is a multi-site console and how each site the person may see is doing. */
export function useConsoleStatus() {
  return useQuery({
    queryKey: ["console", "status"],
    queryFn: ({ signal }) => api<{ enabled: boolean; sites: ConsoleSite[] }>("/api/console/status", { signal }),
    // Switched off (most installations): looked at again every 5 minutes, in case it is turned on, not every 15 s (#536)
    refetchInterval: query => (query.state.data?.enabled === false ? OFF_RECHECK_MS : pollEvery(15_000)(query)),
    staleTime: 10_000,
  });
}

export interface FailoverStatus {
  role: "off" | "primary" | "standby"; headline: string; recording_held: string | null; peer_state: string | null; last_contact_at: string | null;
  takeover_active: boolean; takeover_started_at: string | null; epoch: number; last_error: string | null; last_sync_at: string | null; last_sync_error: string | null; config_created_at: string | null;
  /** How this NVR reaches the other (#502): HTTPS pinned to its certificate, HTTPS checked by certificate authorities, or plain HTTP. */
  link?: "pinned" | "https" | "unencrypted" | null;
}

/** Where failover stands on this NVR (a primary, a standby, or off), for the status area. */
export function useFailoverStatus() {
  return useQuery({
    queryKey: ["failover", "status"],
    queryFn: ({ signal }) => api<FailoverStatus>("/api/failover/status", { signal }),
    // Off (most installations): looked at again every 5 minutes, not every 10 s (#536)
    refetchInterval: query => (query.state.data?.role === "off" ? OFF_RECHECK_MS : pollEvery(10_000)(query)),
    staleTime: 5_000,
  });
}
