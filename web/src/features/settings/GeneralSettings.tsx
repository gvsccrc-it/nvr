import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { formatRelative } from "@/lib/time";
import { api } from "@/api/client";
import type { DisplaySettings } from "@/api/types";
import { TabFooter } from "@/features/admin/TabFooter";
import { failureText, useTabDraft } from "@/features/admin/tabDraft";
import { LiveReadySettings } from "./LiveReadySettings";

const DATE_FORMATS: { value: DisplaySettings["date_format"]; label: string }[] = [
  { value: "friendly", label: "Oct 21, 2026" }, { value: "long", label: "October 21, 2026" }, { value: "iso", label: "2026-10-21" },
  { value: "day-month", label: "21/10/2026" }, { value: "month-day", label: "10/21/2026" },
];

const ZONES: string[] = (() => {
  try {
    return (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf?.("timeZone") ?? [];
  } catch {
    return [];
  }
})();

function megabytes(bytes: number): string {
  return bytes >= 1 << 30 ? `${(bytes / (1 << 30)).toFixed(1)} GB` : `${(bytes / (1 << 20)).toFixed(1)} MB`;
}

interface Worker {
  name: string; mode: "process" | "in_process"; alive: boolean; state?: string; restarts?: number;
  restarts_24h?: number; last_exit_at?: string | null; last_exit_reason?: string | null;
}

/** Cameras in use, with the archived ones apart: "34 cameras" counted 23 that were archived (#741). */
const cameraCount = (all: number, archived: number) => `${all - archived} camera${all - archived === 1 ? "" : "s"}${archived ? ` (and ${archived} archived)` : ""}`;

const times = (count: number) => `${count.toLocaleString()} time${count === 1 ? "" : "s"}`;

/** One worker on the status page (#733): its state once, and for one that has stopped, how often in the last day against all time, when
 * it last stopped and the supervisor's reason. The count alone ("restarted 2,511 times") could not tell an old trouble from one going on now. */
function workerLine(worker: Worker): string {
  const running = worker.alive ? "running" : "not running";
  const parts = [`${worker.name}: ${running}`];
  if (worker.state && worker.state !== running && !(worker.alive && worker.state === "running")) parts.push(worker.state);
  if (worker.restarts) {
    parts.push(`restarted ${times(worker.restarts)} since this NVR was set up, ${times(worker.restarts_24h ?? 0)} in the last 24 hours`);
    if (worker.last_exit_at) parts.push(`last stopped ${formatRelative(worker.last_exit_at)}${worker.last_exit_reason ? `: ${worker.last_exit_reason}` : ""}`);
  }
  return parts.join(" · ");
}

interface SystemStatus {
  version: string;
  application_status: string;
  workers: Worker[];
  configured_administrators: number;
  configured_cameras: number;
  archived_cameras?: number;
  self_test: { passed: boolean; finished_at: string; results: { passed: boolean | null }[] } | null;
  database_size?: { bytes: number; log_bytes: number; tables: { name: string; bytes: number }[] | null; measured_at: string | null; other_bytes: number; free_bytes: number };
  data_disk?: DataDisk;
  housekeeping?: { failing: FailingChore[] };
  acceleration: {
    setting: string;
    selected: string | null;
    ffmpeg: boolean;
    note: string | null;
    disabled_reason: string | null;
    backends: { name: string; label: string; encoder: boolean; device: boolean | null; usable: boolean; detail: string }[];
  };
  live: { viewers: number; audio_listeners: number; conversions: number; converted_viewers: number };
}

/** One of the recorder's housekeeping steps (retention, pruning, the disk watch...) whose last pass failed (#651). */
interface FailingChore { name: string; failing_since: string; last_failed_at: string; kind: string; detail: string }

interface DataDisk {
  path: string;
  total_bytes: number | null;
  free_bytes: number | null;
  used_percent: number | null;
  state: "ok" | "warning" | "critical" | "unknown";
  warn_percent: number;
  fail_percent: number;
  message: string;
  owned: {
    categories: { key: string; label: string; bytes: number; entries: number }[];
    total_bytes: number;
    recovery_leftovers: { name: string; bytes: number }[];
    recovery_leftover_count: number;
    elsewhere: { key: string; path: string; bytes: number }[];
    partial: boolean;
    measured_at: string;
  };
}

const DISK_TONE: Record<DataDisk["state"], "warn" | "bad" | undefined> = { ok: undefined, warning: "warn", critical: "bad", unknown: "warn" };

/** How full the disk holding the database is, and what on it is the NVR's own, largest first (#634). */
/**
 * Says which housekeeping steps are failing. Nothing is shown while they all work. The server log has the detail; only the kind of
 * failure is kept for this page, never its text, which might quote a path or an address.
 */
function HousekeepingStatus({ failing }: { failing: FailingChore[] }) {
  if (!failing.length) return null;
  return (
    <div className="notice" data-tone="warn" role="status" data-testid="housekeeping">
      <p>The recorder&apos;s housekeeping is failing. Recording itself is not affected, but what these steps do (removing old footage, pruning logs, watching the disks) is not being done until they work again:</p>
      <ul className="plain-list" aria-label="Housekeeping steps that are failing">
        {failing.map(chore => (
          <li key={chore.name}>
            <strong>{chore.name}</strong>: {chore.detail || `stopped by an error (${chore.kind})`}, since {formatRelative(chore.failing_since)}
          </li>
        ))}
      </ul>
      <p className="muted">The server log names the cause under &ldquo;Recorder housekeeping&rdquo;.</p>
    </div>
  );
}

function DataDiskStatus({ disk }: { disk: DataDisk }) {
  const tone = DISK_TONE[disk.state];
  return (
    <div data-testid="data-disk">
      {tone ? <p className="notice" data-tone={tone} role="status">{disk.message}</p> : <p>{disk.message}</p>}
      {disk.owned.categories.length ? (
        <>
          <p>The NVR&apos;s own files there, {megabytes(disk.owned.total_bytes)}{disk.owned.partial ? " at least" : ""} in all, largest first:</p>
          <ul className="plain-list" aria-label="The NVR's files on the data disk">
            {disk.owned.categories.map(category => <li key={category.key}>{category.label}: {megabytes(category.bytes)}</li>)}
          </ul>
        </>
      ) : null}
      {disk.owned.recovery_leftover_count ? (
        <>
          <p>Files left from a recovery ({disk.owned.recovery_leftover_count}). The NVR never removes these; delete them once you are sure the NVR runs well:</p>
          <ul className="plain-list" aria-label="Files left from a recovery">
            {disk.owned.recovery_leftovers.map(file => <li key={file.name}>{file.name}: {megabytes(file.bytes)}</li>)}
          </ul>
        </>
      ) : null}
      {disk.owned.elsewhere.map(item => (
        <p key={item.key} className="muted">
          {item.key === "backups" ? "Configuration backups" : "Temporary work"} in {item.path}: {megabytes(item.bytes)}, on another file system (Docker may still keep it on the same host disk).
        </p>
      ))}
      <p className="muted">Container logs are kept by Docker on the host, not by the NVR: at most 100 MB with the supplied compose file.</p>
    </div>
  );
}

const ACCELERATION_NAME: Record<string, string> = { nvenc: "NVIDIA NVENC/NVDEC", qsv: "Intel Quick Sync", vaapi: "VAAPI" };

/** Site date/time display with a server-rendered preview, and the system's own status. */
export function GeneralSettings() {
  const client = useQueryClient();
  const display = useQuery({ queryKey: ["settings", "display"], queryFn: ({ signal }) => api<DisplaySettings>("/api/settings/display", { signal }) });
  const system = useQuery({ queryKey: ["system", "status"], queryFn: ({ signal }) => api<SystemStatus>("/api/system/status", { signal }), refetchInterval: 15_000 });
  const published = useMemo(() => (display.data ? { time_zone: display.data.time_zone, date_format: display.data.date_format, clock_format: display.data.clock_format } : undefined), [display.data]);
  const tab = useTabDraft(published, {
    label: "Date and time display",
    editable: true,
    save: async (draft, base) => {
      try {
        const saved = await api<DisplaySettings>("/api/settings/display", { method: "PUT", body: draft });
        client.setQueryData(["settings", "display"], saved);
        return { ok: true, base: { time_zone: saved.time_zone, date_format: saved.date_format, clock_format: saved.clock_format }, outcome: { tone: "good", text: "Saved. Times everywhere, including new exports, use these settings." } };
      } catch (error) {
        return { ok: false, base, outcome: { tone: "bad", text: `Not saved: ${failureText(error)}.` } };
      }
    },
  });
  const [preview, setPreview] = useState<{ text?: string; error?: string }>({});

  // The preview is rendered by the server, exactly as exports and the timeline will show it.
  useEffect(() => {
    if (!tab.draft) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      api<{ preview: string }>("/api/settings/display/preview", { method: "POST", body: tab.draft, signal: controller.signal })
        .then(result => setPreview({ text: result.preview }))
        .catch(error => !controller.signal.aborted && setPreview({ error: failureText(error) }));
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [tab.draft]);

  if (!tab.draft) return <p className="muted">Loading…</p>;
  const draft = tab.draft;
  return (
    <>
      <form className="tab-form" aria-label="Date and time display" noValidate onSubmit={event => { event.preventDefault(); void tab.save(); }}>
        <fieldset className="field-group">
          <legend>Site date and time</legend>
          <label className="field"><span>Time zone</span>
            <input list="settings-zones" value={draft.time_zone} autoComplete="off" onChange={event => tab.change({ time_zone: event.target.value })} />
            <datalist id="settings-zones">{ZONES.map(zone => <option key={zone} value={zone} />)}</datalist>
          </label>
          <label className="field"><span>Date format</span>
            <select value={draft.date_format} onChange={event => tab.change({ date_format: event.target.value as DisplaySettings["date_format"] })}>
              {DATE_FORMATS.map(format => <option key={format.value} value={format.value}>{format.label}</option>)}
            </select>
          </label>
          <div className="segmented" role="radiogroup" aria-label="Clock">
            <label><input type="radio" checked={draft.clock_format === "12"} onChange={() => tab.change({ clock_format: "12" })} /> 12-hour</label>
            <label><input type="radio" checked={draft.clock_format === "24"} onChange={() => tab.change({ clock_format: "24" })} /> 24-hour</label>
          </div>
          <p className="field-hint" aria-live="polite">
            {preview.error ? <span className="field-error">{preview.error}</span> : preview.text ? <>Preview: <strong data-testid="display-preview">{preview.text}</strong></> : "Preview loading…"}
          </p>
        </fieldset>
        <TabFooter outcome={tab.outcome} dirty={tab.dirty} saving={tab.saving} onRevert={tab.revert} blocked={preview.error ?? null} />
      </form>
      <LiveReadySettings />
      <section className="field-group settings-block" aria-label="System status">
        <h2 className="field-heading">System status</h2>
        {system.data ? (
          <>
            <p>Version {system.data.version} · {system.data.application_status === "healthy" ? "All workers running" : "Degraded"} · {cameraCount(system.data.configured_cameras, system.data.archived_cameras ?? 0)} · {system.data.configured_administrators} administrator{system.data.configured_administrators === 1 ? "" : "s"}</p>
            <ul className="plain-list">
              {system.data.workers.map(worker => <li key={worker.name}>{workerLine(worker)}</li>)}
            </ul>
            <p data-testid="video-acceleration">
              Video conversion and decoding: {system.data.acceleration.selected ? `hardware (${ACCELERATION_NAME[system.data.acceleration.selected] ?? system.data.acceleration.selected})` : "software"}
              {system.data.acceleration.disabled_reason ? ` · ${system.data.acceleration.disabled_reason}` : system.data.acceleration.note ? ` · ${system.data.acceleration.note}` : ""}
              {system.data.live.conversions ? ` · ${system.data.live.conversions} H.265 conversion${system.data.live.conversions === 1 ? "" : "s"} serving ${system.data.live.converted_viewers} viewer${system.data.live.converted_viewers === 1 ? "" : "s"}` : ""}
            </p>
            {system.data.acceleration.backends.length ? (
              <ul className="plain-list" aria-label="Hardware acceleration found">
                {system.data.acceleration.backends.map(backend => <li key={backend.name}>{backend.label}: {backend.usable ? "working" : "not available"} · {backend.detail}</li>)}
              </ul>
            ) : null}
            {system.data.data_disk ? <DataDiskStatus disk={system.data.data_disk} /> : null}
            <HousekeepingStatus failing={system.data.housekeeping?.failing ?? []} />
            {system.data.database_size ? (
              <div data-testid="database-size">
                <p>
                  Database: {megabytes(system.data.database_size.bytes)}{system.data.database_size.log_bytes ? ` (and ${megabytes(system.data.database_size.log_bytes)} of recent changes not yet folded in)` : ""}.
                  {system.data.database_size.tables ? ` Largest tables, measured ${formatRelative(system.data.database_size.measured_at ?? "")}:` : " Which tables hold it is measured after the nightly self-test."}
                </p>
                {system.data.database_size.tables ? (
                  <ul className="plain-list" aria-label="Largest database tables">
                    {system.data.database_size.tables.slice(0, 6).map(table => <li key={table.name}>{table.name}: {megabytes(table.bytes)}</li>)}
                  </ul>
                ) : null}
              </div>
            ) : null}
            <p data-testid="self-test-summary">
              {system.data.self_test
                ? `Self-test ${system.data.self_test.passed ? "passed" : `failed ${system.data.self_test.results.filter(result => result.passed === false).length} check(s)`} ${formatRelative(system.data.self_test.finished_at)}.`
                : "The self-test has not run yet."}{" "}
              <Link to="/settings/coverage">Coverage &amp; self-test</Link>
            </p>
          </>
        ) : <p className="muted">{system.error ? failureText(system.error) : "Loading…"}</p>}
      </section>
    </>
  );
}
