import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "@/api/client";
import { TabFooter } from "@/features/admin/TabFooter";
import { alarmKeys } from "@/features/alarms/api";
import { failureText, useTabDraft } from "@/features/admin/tabDraft";
import { formatRelative } from "@/lib/time";
import { SectionPanel, SectionTabs } from "./SectionTabs";

interface Headroom {
  headroom_bytes: number; headroom_is_default: boolean; headroom_default_bytes: number; below_headroom: boolean; removing_oldest_footage: boolean;
  removed_24h_segments: number; removed_24h_bytes: number; short_bytes: number; last_checked_at: string | null; oldest_footage_days: number | null; longest_policy_days: number | null;
}
interface Volume {
  id: string; headroom: Headroom; relative_path: string | null; state: string; free_bytes: number | null; capacity_bytes: number | null; shares_disk_with?: string[];
  write_latency_ms: number | null; retention_at_risk: boolean; cameras: { id: string; name: string; archived?: boolean }[];
}
interface Run { id: string; kind: string; status: string; created_at: string; finished_at: string | null; file_name: string | null; size_bytes: number | null; error: string | null }
interface BackupStatus {
  enabled: boolean; disabled_reason: string | null; destination: string; destination_error: string | null; keep: number;
  schedule: { local_time: string; time_zone: string }; last_success: Run | null; last_failure: Run | null; age_hours: number | null;
  stale: boolean; stored: { file_name: string; size_bytes: number }[]; runs: Run[]; footage_included: boolean;
}

interface DiskReading {
  volume_id: string; available: boolean; state: "healthy" | "warning" | "failing" | "unavailable"; reason: string | null; model: string | null;
  temperature_c: number | null; power_on_hours: number | null; findings: string[]; checked_at: string; device: string | null;
}
interface CameraForecast {
  id: string; name: string; volume_id: string; policy_days: number; forecast_days: number | null; write_bytes_per_day: number; state: "ok" | "below_policy" | "not_forecast";
  below_policy: boolean; days_until_shortfall: number | null; message: string; suggestions: string[];
}
interface Forecast { cameras: CameraForecast[]; disks: { volume_ids: string[]; free_bytes: number; budget_bytes: number; needed_bytes: number; fits: boolean }[]; warn_days: number; window_hours: number; note: string }

/** States that need more than their one word (#479): the folder is there but the disk the NVR recorded to is not. */
/** A volume the NVR cannot use now, said on its headroom card: the card used to read as if all was well (#732). */
const NOT_THERE: Record<string, string> = {
  missing: "This volume is missing: its folder is not there, or its disk is not mounted.",
  unavailable: "This volume cannot be read.",
  disk_not_mounted: "This volume's disk is not mounted.",
  wrong_disk: "The disk at this volume belongs to another NVR.",
};

const VOLUME_STATE: Record<string, string> = { disk_not_mounted: "disk not mounted", wrong_disk: "another NVR's disk", read_only: "read only" };

/** What forgetting a replaced disk's footage takes with it, in a sentence each; says so when nothing rests on it. */
function newDiskConsequences(resting: { recordings: number; holds: number; exports: number }): string {
  const count = (number: number, one: string, many: string) => `${number} ${number === 1 ? one : many}`;
  const lines = [`${count(resting.recordings, "recording", "recordings")} will be forgotten.`];
  if (resting.holds) lines.push(`${count(resting.holds, "preservation hold rests", "preservation holds rest")} on that footage and will be left with nothing to preserve.`);
  if (resting.exports) lines.push(`${count(resting.exports, "queued or running export", "queued or running exports")} will lose footage.`);
  if (!resting.holds && !resting.exports) lines.push("No preservation hold and no queued export rests on that footage.");
  return lines.join("\n");
}

/**
 * A volume the NVR is refusing to use, and the one way to tell it the disk was replaced on purpose.
 * Nothing is recorded to such a volume and none of its footage is removed until its disk is back or this is confirmed.
 */
function ReplacedDisk({ volume, onDone }: { volume: Volume; onDone: () => void }) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<number | null>(null);
  async function replace() {
    setBusy(true);
    setError(null);
    try {
      // What rests on the old disk's footage is said before anything is forgotten (#647).
      const resting = await api<{ recordings: number; holds: number; exports: number }>(`/api/storage/${encodeURIComponent(volume.id)}/new-disk`);
      if (!window.confirm(`Use the disk now mounted for “${volume.id}” as a new, empty disk? The NVR will forget the footage that was on the old disk: it can no longer be played or exported from this NVR, even if the old disk is connected again.\n\n${newDiskConsequences(resting)}`)) {
        setBusy(false);
        return;
      }
      const result = await api<{ footage_rows_removed: number }>(`/api/storage/${encodeURIComponent(volume.id)}/new-disk`, { method: "POST" });
      setDone(result.footage_rows_removed);
      onDone();
    } catch (problem) {
      setError(failureText(problem, "The disk could not be taken into use."));
    }
    setBusy(false);
  }
  if (done !== null) return <p className="notice" data-tone="good" role="status">The disk mounted for {volume.id} is now its recordings disk. {done} recording{done === 1 ? "" : "s"} from the old disk were forgotten.</p>;
  return (
    <div className="notice" data-tone="warn" role="alert" aria-label={`Recordings disk for ${volume.id}`}>
      <p>
        {volume.state === "wrong_disk"
          ? <>The disk mounted for <strong>{volume.id}</strong> belongs to another NVR.</>
          : <>The disk <strong>{volume.id}</strong> recorded to is not mounted: its folder is there, but its footage is not.</>}
        {" "}Nothing is being recorded to it, and none of its footage is being removed. Check that the right disk is connected and mounted on the NVR host; recording carries on by itself when it is back.
      </p>
      <p>Only if you replaced the disk on purpose:</p>
      <div className="field-actions">
        <button type="button" className="button" data-variant="danger" disabled={busy} onClick={() => void replace()}>{busy ? "Working…" : `This is a new, empty disk for ${volume.id}`}</button>
        {error ? <span className="field-error" role="alert">{error}</span> : null}
      </div>
    </div>
  );
}

const DISK_STATE = { healthy: "Healthy", warning: "Warning", failing: "Failing", unavailable: "Not available" } as const;

const size = (bytes: number | null | undefined) => {
  if (bytes === null || bytes === undefined) return "unknown";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
};

const GIB = 1024 ** 3;

/**
 * One volume's headroom: the free space the NVR keeps by deleting the oldest footage, and what that is doing now.
 * The card is keyed by the volume alone. Keyed by the saved value too, it was rebuilt as soon as the new value was read back,
 * and "Headroom saved." vanished a moment after it appeared.
 */
function HeadroomCard({ volume, onSaved }: { volume: Volume; onSaved: () => void }) {
  const info = volume.headroom;
  const [gigabytes, setGigabytes] = useState((info.headroom_bytes / GIB).toFixed(1));
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  async function save(bytes: number | null) {
    setError(null);
    setSaved(false);
    try {
      const result = await api<Headroom>(`/api/storage/${encodeURIComponent(volume.id)}/headroom`, { method: "PUT", body: { headroom_bytes: bytes } });
      setGigabytes((result.headroom_bytes / GIB).toFixed(1));
      setSaved(true);
      onSaved();
    } catch (problem) {
      setError(failureText(problem, "The headroom could not be saved."));
    }
  }
  const parsed = Number(gigabytes);
  const valid = gigabytes.trim() !== "" && Number.isFinite(parsed) && parsed >= 0;
  const behind = info.longest_policy_days !== null && info.oldest_footage_days !== null && info.oldest_footage_days < info.longest_policy_days - 1;
  return (
    <article className="field-group settings-block" aria-label={`Headroom for ${volume.id}`}>
      <h3 className="field-heading">Headroom for {volume.id}</h3>
      <form className="tab-form" onSubmit={event => { event.preventDefault(); if (valid) void save(Math.round(parsed * GIB)); }}>
        <label className="field"><span>Free space to keep on {volume.id} (GB)</span>
          <input type="number" min="0" step="0.1" value={gigabytes} onChange={event => { setGigabytes(event.target.value); setSaved(false); }} />
        </label>
        <div className="field-actions">
          <button type="submit" className="button" data-variant="primary" disabled={!valid}>Save headroom for {volume.id}</button>
          <button type="button" className="button" data-variant="ghost" disabled={info.headroom_is_default} onClick={() => void save(null)}>Use the default for {volume.id}</button>
        </div>
      </form>
      {error ? <p className="field-error" role="alert">{error}</p> : null}
      {saved ? <p className="notice" data-tone="good" role="status">Headroom saved.</p> : null}
      {NOT_THERE[volume.state] ? <p className="notice" data-tone="bad" role="alert">{NOT_THERE[volume.state]} Nothing can be recorded to it and no headroom is being kept on it until it is back.</p> : null}
      {volume.shares_disk_with?.length ? <p className="muted">This volume is on the same disk as {volume.shares_disk_with.join(", ")}: the free space shown is one amount of room shared between them.</p> : null}
      <ul className="status-list" aria-label={`Headroom status for ${volume.id}`} hidden={Boolean(NOT_THERE[volume.state])}>
        <li>Keeping {size(info.headroom_bytes)} free{info.headroom_is_default ? ` (the default: 5% of the volume, at least ${size(Math.min(info.headroom_default_bytes, 5 * GIB))})` : ""}. Free now: {size(volume.free_bytes)}.</li>
        {info.removing_oldest_footage || info.below_headroom
          ? <li data-tone="warn">Below the headroom now, so the oldest footage on this volume is being deleted to keep it free.</li> : <li>Above the headroom: nothing is being deleted for it.</li>}
        {info.removed_24h_segments > 0
          ? <li>Deleted in the last 24 hours to keep it: {info.removed_24h_segments} segment{info.removed_24h_segments === 1 ? "" : "s"} ({size(info.removed_24h_bytes)}).</li> : null}
        {info.oldest_footage_days !== null && info.longest_policy_days !== null
          ? <li data-tone={behind ? "warn" : undefined}>The oldest footage kept is about {info.oldest_footage_days} days old{behind ? `, so this volume cannot hold the ${info.longest_policy_days}-day retention policy at the current write rate` : `, against a ${info.longest_policy_days}-day retention policy`}.</li> : null}
        {info.short_bytes > 0
          ? <li data-tone="warn">{size(info.short_bytes)} short of the headroom: the rest is held, being exported, kept for an alarm or being played, which is never deleted.</li> : null}
      </ul>
    </article>
  );
}

/** Storage volumes and their health, the retention default, and configuration backups. */
const SECTIONS = [
  { id: "volumes", label: "Volumes" }, { id: "headroom", label: "Headroom" }, { id: "disks", label: "Disk health" },
  { id: "forecast", label: "Forecast" }, { id: "retention", label: "Retention" }, { id: "backups", label: "Backups" },
];

export function StorageSettings() {
  const client = useQueryClient();
  const storage = useQuery({ queryKey: ["storage"], queryFn: ({ signal }) => api<{ volumes: Volume[]; minimum_free_bytes: number }>("/api/storage", { signal }), refetchInterval: 30_000 });
  const backups = useQuery({
    queryKey: ["backups"],
    queryFn: ({ signal }) => api<BackupStatus>("/api/backups", { signal }),
    refetchInterval: query => (query.state.data?.runs.some(run => run.status === "queued" || run.status === "running") ? 2_000 : 30_000),
  });
  const disks = useQuery({ queryKey: ["storage", "disk-health"], queryFn: ({ signal }) => api<{ disks: DiskReading[] }>("/api/storage/disk-health", { signal }).then(body => body.disks), refetchInterval: 60_000 });
  const forecast = useQuery({ queryKey: ["storage", "forecast"], queryFn: ({ signal }) => api<Forecast>("/api/storage/forecast", { signal }), refetchInterval: 5 * 60_000 });
  const [backupError, setBackupError] = useState<string | null>(null);
  const [queued, setQueued] = useState(false);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);

  async function checkDisks() {
    setChecking(true);
    setCheckError(null);
    try {
      client.setQueryData(["storage", "disk-health"], (await api<{ disks: DiskReading[] }>("/api/storage/disk-health/refresh", { method: "POST" })).disks);
      void client.invalidateQueries({ queryKey: ["incidents"] });
    } catch (error) {
      setCheckError(failureText(error));
    }
    setChecking(false);
  }

  async function backupNow() {
    setBackupError(null);
    try {
      await api("/api/backups", { method: "POST" });
      setQueued(true);
      await client.invalidateQueries({ queryKey: ["backups"] });
    } catch (error) {
      setBackupError(failureText(error));
    }
  }

  const status = backups.data;
  const active = status?.runs.find(run => run.status === "queued" || run.status === "running");
  return (
    <SectionTabs label="Storage sections" tabs={SECTIONS}>
      <SectionPanel id="volumes">
      <section className="field-group" aria-label="Storage volumes">
        <h2 className="field-heading">Storage volumes</h2>
        {storage.data ? (
          <table className="inventory-table">
            <thead><tr><th scope="col">Volume</th><th scope="col">State</th><th scope="col">Free</th><th scope="col">Write latency</th><th scope="col">Cameras</th></tr></thead>
            <tbody>
              {storage.data.volumes.map(volume => (
                <tr key={volume.id} data-state={volume.state}>
                  <td>{volume.id}{volume.relative_path ? <span className="muted mono"> · {volume.relative_path}</span> : null}</td>
                  <td>{VOLUME_STATE[volume.state] ?? volume.state}{volume.retention_at_risk ? <span className="field-error"> · retention at risk</span> : null}</td>
                  <td>{size(volume.free_bytes)}{volume.capacity_bytes ? ` of ${size(volume.capacity_bytes)}` : ""}</td>
                  <td>{volume.write_latency_ms === null ? "—" : `${volume.write_latency_ms} ms`}</td>
                  <td>{volume.cameras.filter(camera => !camera.archived).length}{volume.cameras.some(camera => camera.archived) ? <span className="muted"> · {volume.cameras.filter(camera => camera.archived).length} archived</span> : null}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <p className="muted">{storage.error ? failureText(storage.error) : "Loading…"}</p>}
        {(storage.data?.volumes ?? []).filter(volume => volume.state === "disk_not_mounted" || volume.state === "wrong_disk").map(volume => (
          <ReplacedDisk key={volume.id} volume={volume} onDone={() => { void client.invalidateQueries({ queryKey: ["storage"] }); void client.invalidateQueries({ queryKey: ["incidents"] }); }} />
        ))}
        <p className="muted field-hint">Volumes are configured on the NVR host. Assign a policy group to a volume in Groups &amp; Policies.</p>
      </section>

      </SectionPanel>
      <SectionPanel id="headroom">
      <section className="field-group" aria-label="Storage headroom">
        <h2 className="field-heading">Storage headroom</h2>
        <p className="muted field-hint">
          A recorder fills its disks, so storage space comes before the retention policy. Each volume keeps this much free space: when it falls below, the oldest footage on the volume is deleted until it is free again,
          even if it is still inside its retention policy. Footage that is held, being exported, kept for an alarm or being played is never deleted. The headroom keeps room for recording and for exports.
        </p>
        {(storage.data?.volumes ?? []).filter(volume => volume.headroom).map(volume => <HeadroomCard key={volume.id} volume={volume} onSaved={() => void client.invalidateQueries({ queryKey: ["storage"] })} />)}
      </section>

      </SectionPanel>
      <SectionPanel id="disks">
      <section className="field-group" aria-label="Disk health">
        <h2 className="field-heading">Disk health</h2>
        <p className="muted field-hint">
          SMART health of the disk behind each volume, read where the container can reach the disk. A failing disk, or signs that usually come before failure, raises an incident.
          Where it cannot, it says so here: it is never assumed healthy.
        </p>
        {disks.data && disks.data.length ? (
          <table className="inventory-table" aria-label="Disk health by volume">
            <thead><tr><th scope="col">Volume</th><th scope="col">Disk</th><th scope="col">Health</th><th scope="col">Details</th><th scope="col">Read</th></tr></thead>
            <tbody>
              {disks.data.map(disk => (
                <tr key={disk.volume_id} data-state={disk.state}>
                  <th scope="row">{disk.volume_id}</th>
                  <td>{disk.model ?? disk.device ?? "—"}{disk.temperature_c !== null ? ` · ${disk.temperature_c} °C` : ""}</td>
                  <td>{DISK_STATE[disk.state]}</td>
                  <td>
                    {disk.available
                      ? (disk.findings.length ? <ul className="plain-list">{disk.findings.map(finding => <li key={finding}>{finding}</li>)}</ul> : "No problems reported")
                      : <span className="muted">Not available: {disk.reason}</span>}
                  </td>
                  <td>{formatRelative(disk.checked_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <p className="muted">{disks.error ? failureText(disks.error) : disks.isPending ? "Loading…" : "Disk health is not available: no disk has been read yet. Use Check disks now."}</p>}
        <div className="field-actions">
          <button type="button" className="button" onClick={() => void checkDisks()} disabled={checking}>{checking ? "Checking…" : "Check disks now"}</button>
          {checkError ? <span className="field-error" role="alert">{checkError}</span> : null}
        </div>
      </section>

      </SectionPanel>
      <SectionPanel id="forecast">
      <section className="field-group" aria-label="Retention forecast">
        <h2 className="field-heading">Retention forecast</h2>
        {forecast.data ? (
          <>
            <p className="muted field-hint">{forecast.data.note}</p>
            {forecast.data.cameras.some(camera => camera.below_policy) ? null : <p className="notice" data-tone="good" role="note">Every camera that can be forecast keeps its retention policy.</p>}
            <table className="inventory-table" aria-label="Retention forecast by camera">
              <thead><tr><th scope="col">Camera</th><th scope="col">Policy</th><th scope="col">Kept</th><th scope="col">Writes</th><th scope="col">Forecast</th></tr></thead>
              <tbody>
                {forecast.data.cameras.map(camera => (
                  <tr key={camera.id} data-state={camera.state}>
                    <th scope="row">{camera.name}</th>
                    <td>{camera.policy_days} days</td>
                    <td>{camera.forecast_days === null ? "—" : `about ${Math.round(camera.forecast_days)} days`}</td>
                    <td>{camera.write_bytes_per_day ? `${size(camera.write_bytes_per_day)} a day` : "—"}</td>
                    <td>{camera.message}{camera.below_policy && camera.days_until_shortfall !== null ? ` · ${camera.days_until_shortfall < 1 ? "the oldest footage is already removed early, or will be within a day" : `the oldest footage starts to be removed early in about ${Math.round(camera.days_until_shortfall)} days`}` : ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {forecast.data.cameras.filter(camera => camera.suggestions.length).map(camera => (
              <div key={camera.id} className="field-hint">
                <strong>To fix {camera.name}:</strong>
                <ul className="plain-list">{camera.suggestions.map(suggestion => <li key={suggestion}>{suggestion}</li>)}</ul>
              </div>
            ))}
          </>
        ) : <p className="muted">{forecast.error ? failureText(forecast.error) : "Loading…"}</p>}
      </section>

      </SectionPanel>
      <SectionPanel id="retention">
      <section className="field-group" aria-label="Retention default">
        <h2 className="field-heading">Retention default</h2>
        <p>Footage is kept for 30 days unless a group or camera sets its own retention. Held, playing and exporting footage is never removed early.</p>
      </section>

      <AlarmFootage />
      <ExportStorage />
      </SectionPanel>
      <SectionPanel id="backups">
      <section className="field-group" aria-label="Configuration backups">
        <h2 className="field-heading">Configuration backups</h2>
        {status ? (
          <>
            {status.enabled ? (
              <p className="notice" data-tone={status.stale ? "warn" : "good"}>
                {status.last_success
                  ? `Last backup ${formatRelative(status.last_success.finished_at)} (${status.last_success.file_name}, ${size(status.last_success.size_bytes)}).`
                  : "No backup has completed yet."}
                {status.stale ? " Backups are overdue." : ""}
              </p>
            ) : <p className="notice" data-tone="warn">Backups are disabled: {status.disabled_reason}</p>}
            {status.last_failure && (!status.last_success || (status.last_failure.finished_at ?? "") > (status.last_success.finished_at ?? "")) ? (
              <p className="notice" data-tone="bad">The latest backup failed {formatRelative(status.last_failure.finished_at)}: {status.last_failure.error}</p>
            ) : null}
            <dl className="details">
              <dt>Schedule</dt><dd>Daily at {status.schedule.local_time} ({status.schedule.time_zone}), keeping {status.keep}</dd>
              <dt>Destination</dt><dd className="mono">{status.destination}{status.destination_error ? ` · ${status.destination_error}` : ""}</dd>
              <dt>Contents</dt><dd>Settings, cameras, users and policies, encrypted. Recorded footage is not included.</dd>
              <dt>Stored backups</dt><dd>{status.stored.length ? status.stored.map(file => file.file_name).join(", ") : "None"}</dd>
            </dl>
            <div className="field-actions">
              <button type="button" className="button" data-variant="primary" onClick={() => void backupNow()} disabled={!status.enabled || Boolean(active)}>
                {active ? `Backup ${active.status}…` : "Back up now"}
              </button>
              {queued && !active ? <span role="status" className="test-ok">Backup finished: {status.runs[0]?.status}{status.runs[0]?.error ? ` · ${status.runs[0].error}` : ""}.</span> : null}
              {backupError ? <span className="field-error" role="alert">{backupError}</span> : null}
            </div>
          </>
        ) : <p className="muted">{backups.error ? failureText(backups.error) : "Loading…"}</p>}
      </section>
      </SectionPanel>
    </SectionTabs>
  );
}

type AlarmSettings = { resolved_footage_days: number; history_days: number };

type ExportStorageInfo = {
  budget_bytes: number; share: number; total_used_bytes: number; retention_days: number; max_retention_days: number;
  used_bytes: { exports: number; case_packages: number; playback_copies: number };
};

/** One disk budget for exports, case packages and playback copies, so making them cannot push recordings out; and how long exports are kept. */
function ExportStorage() {
  const client = useQueryClient();
  const info = useQuery({ queryKey: ["export-storage"], queryFn: ({ signal }) => api<ExportStorageInfo>("/api/export-storage", { signal }) });
  const tab = useTabDraft(info.data ? { retention_days: info.data.retention_days } : undefined, {
    label: "Exports and copies",
    editable: true,
    save: async (draft, base) => {
      try {
        const saved = await api<ExportStorageInfo>("/api/export-storage", { method: "PUT", body: draft });
        client.setQueryData(["export-storage"], saved);
        return { ok: true, base: { retention_days: saved.retention_days }, outcome: { tone: "good", text: "Saved." } };
      } catch (error) {
        return { ok: false, base, outcome: { tone: "bad", text: `Not saved: ${failureText(error)}.` } };
      }
    },
  });
  const data = info.data;
  const days = tab.draft?.retention_days;
  const max = data?.max_retention_days ?? 30;
  return (
    <form className="field-group" aria-label="Exports and copies" noValidate onSubmit={event => { event.preventDefault(); void tab.save(); }}>
      <h2 className="field-heading">Exports and copies</h2>
      {data && tab.draft ? (
        <>
          <p className="muted field-hint">
            Exports, case packages and playback copies (masked or converted for the browser) share {Math.round(data.share * 100)}% of the recordings disk,
            so making them never pushes recordings out. At the limit, playback copies are removed first; then a new export is refused, with the reason.
          </p>
          <dl className="details" aria-label="Use of the export budget">
            <dt>Exports</dt><dd>{size(data.used_bytes.exports)}</dd>
            <dt>Case packages</dt><dd>{size(data.used_bytes.case_packages)}</dd>
            <dt>Playback copies</dt><dd>{size(data.used_bytes.playback_copies)}</dd>
            <dt>In all</dt><dd>{size(data.total_used_bytes)} of {size(data.budget_bytes)}</dd>
          </dl>
          <label className="field"><span>Days to keep finished exports</span>
            <input type="number" min={1} max={max} value={days === undefined || Number.isNaN(days) ? "" : days}
                   onChange={event => tab.change({ retention_days: event.target.value === "" ? Number.NaN : Number(event.target.value) })} />
          </label>
          <TabFooter outcome={tab.outcome} dirty={tab.dirty} saving={tab.saving} onRevert={tab.revert}
                     blocked={wholeDays(days, 1, max) ? null : `Keep exports for a whole number of days from 1 to ${max}.`} />
        </>
      ) : <p className="muted">{info.error ? failureText(info.error) : "Loading…"}</p>}
    </form>
  );
}

const wholeDays = (value: number | undefined, low: number, high: number) => value !== undefined && Number.isInteger(value) && value >= low && value <= high;

/** How long a resolved alarm keeps its footage beyond the camera's retention, and how long resolved alarms and rule events are kept at all. */
function AlarmFootage() {
  const client = useQueryClient();
  const settings = useQuery({ queryKey: alarmKeys.settings, queryFn: ({ signal }) => api<AlarmSettings>("/api/alarm-settings", { signal }) });
  const tab = useTabDraft(settings.data, {
    label: "Alarm footage",
    editable: true,
    save: async (draft, base) => {
      try {
        const saved = await api<AlarmSettings>("/api/alarm-settings", { method: "PUT", body: draft });
        client.setQueryData(alarmKeys.settings, saved);
        return { ok: true, base: saved, outcome: { tone: "good", text: "Saved." } };
      } catch (error) {
        return { ok: false, base, outcome: { tone: "bad", text: `Not saved: ${failureText(error)}.` } };
      }
    },
  });
  const days = tab.draft?.resolved_footage_days;
  const history = tab.draft?.history_days;
  const number = (text: string) => (text === "" ? Number.NaN : Number(text));
  const blocked = !wholeDays(days, 0, 3650) ? "Enter a whole number of days from 0 to 3650 for alarm footage."
    : !wholeDays(history, 7, 3650) ? "Keep alarm history for a whole number of days from 7 to 3650." : null;
  return (
    <form className="field-group" aria-label="Alarm footage" noValidate onSubmit={event => { event.preventDefault(); void tab.save(); }}>
      <h2 className="field-heading">Alarm footage</h2>
      <p className="muted field-hint">Footage around an alarm is kept, whatever the camera's retention, until the alarm is resolved and then for this many days.</p>
      {tab.draft ? (
        <>
          <label className="field"><span>Days to keep after resolution</span>
            <input type="number" min={0} max={3650} value={Number.isNaN(days) ? "" : days}
                   onChange={event => tab.change({ resolved_footage_days: number(event.target.value) })} />
          </label>
          <label className="field"><span>Days to keep resolved alarms and rule events</span>
            <input type="number" min={7} max={3650} value={Number.isNaN(history) ? "" : history}
                   onChange={event => tab.change({ history_days: number(event.target.value) })} />
          </label>
          <p className="muted field-hint">
            Older resolved alarms and rule events are removed (never sooner than their footage above). An alarm nobody resolves is closed after
            30 days. Alarms in a case, or over held footage, are kept. Recovered incidents, and incident history, are kept for the same number of days.
          </p>
          <TabFooter outcome={tab.outcome} dirty={tab.dirty} saving={tab.saving} onRevert={tab.revert} blocked={blocked} />
        </>
      ) : <p className="muted">{settings.error ? failureText(settings.error) : "Loading…"}</p>}
    </form>
  );
}
