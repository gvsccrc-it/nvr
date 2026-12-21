import * as Tabs from "@radix-ui/react-tabs";
import { useEffect, useRef, useState } from "react";
import { NavLink, useNavigate } from "react-router";
import { create } from "zustand";
import { ApiError } from "@/api/client";
import { useScrollHint } from "@/lib/scrollHint";
import { useAcknowledgeChainBreak, useAcknowledgeIncident, useCameras, useConsoleStatus, useExportJobs, useFailoverStatus, useOpenIncidents, type ConsoleSite, type FailoverStatus } from "@/api/queries";
import type { Camera, Incident } from "@/api/types";
import { Drawer } from "@/components/Drawer";
import { AlarmsInbox } from "@/features/alarms/AlarmsInbox";
import { useAlarmCounts } from "@/features/alarms/api";
import { ExportJobs } from "@/features/exports/ExportJobs";
import { useEndWindow, useMaintenance, type MaintenanceWindow } from "@/features/maintenance/api";
import { ExtendWindow } from "@/features/maintenance/ExtendWindow";
import { usePlaybackStore } from "@/features/playback/store";
import { formatRelative } from "@/lib/time";
import { summarize, type StatusSummary, type Tone } from "./summary";

type Section = "video" | "recording" | "incidents" | "jobs" | "sites" | "failover" | "maintenance";

/** Which part of the status drawer is open; other workspaces can open it (for example, export jobs). */
export const useStatusPanel = create<{ section: Section | null; show: (section: Section | null) => void }>(set => ({
  section: null,
  show: section => set({ section }),
}));

/** Whether the alarm inbox is open, and on which alarm (for example one opened from a notification). */
export const useAlarmInbox = create<{ open: boolean; alarmId: string | null; setOpen: (open: boolean) => void; openAlarm: (id: string) => void }>(set => ({
  open: false,
  alarmId: null,
  setOpen: open => set(open ? { open } : { open, alarmId: null }),
  openAlarm: id => set({ open: true, alarmId: id }),
}));

/**
 * A notification or digest opens the app at /?alarm=<id> (show that alarm), /playback?playback=<camera>&at=<time> (open Playback there) or
 * /?incident=<id> (open the incidents): do it, and tidy the address.
 */
function useLinkFromAddress() {
  const navigate = useNavigate();
  useEffect(() => {
    const url = new URL(window.location.href);
    const alarm = url.searchParams.get("alarm");
    const camera = url.searchParams.get("playback");
    const at = Date.parse(url.searchParams.get("at") ?? "");
    const incident = url.searchParams.get("incident");
    if (!alarm && !camera && !incident) return;
    if (alarm) useAlarmInbox.getState().openAlarm(alarm);
    if (camera) {
      usePlaybackStore.getState().openInPlayback(camera, Number.isNaN(at) ? undefined : at);
      navigate("/playback");
    }
    if (incident) useStatusPanel.getState().show("incidents");
    for (const key of ["alarm", "playback", "at", "incident"]) url.searchParams.delete(key);
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }, [navigate]);
}

function failoverTone(status: FailoverStatus): Tone {
  if (status.role === "standby") return status.takeover_active ? "bad" : status.last_sync_error ? "warn" : "good";
  return status.peer_state === "ok" ? "good" : status.peer_state === "unreachable" || status.peer_state === "refused" || status.peer_state === "error" ? "warn" : "warn";
}

function failoverLabel(status: FailoverStatus): string {
  if (status.role === "standby") return status.takeover_active ? "Failover: standby recording" : "Failover: standby";
  return status.peer_state === "ok" ? "Failover: standby watching" : status.peer_state === "handback" ? "Failover: bringing footage back" : "Failover: check standby";
}

function Chip({ tone, label, onClick }: { tone: Tone; label: string; onClick: () => void }) {
  return (
    <button type="button" className="status-chip" onClick={onClick}>
      <span className="status-dot" data-tone={tone} aria-hidden="true" />
      <span>{label}</span>
    </button>
  );
}

/** Compact operational status that stays available in every workspace. */
export function StatusArea() {
  const cameras = useCameras();
  const incidents = useOpenIncidents();
  const jobs = useExportJobs();
  const consoleStatus = useConsoleStatus();
  const failover = useFailoverStatus().data;
  const sites = consoleStatus.data?.enabled ? consoleStatus.data.sites : [];
  const downSites = sites.filter(site => site.state === "unreachable" || site.state === "refused");
  const section = useStatusPanel(state => state.section);
  const setSection = useStatusPanel(state => state.show);
  const summary = summarize(cameras.data, incidents.data, jobs.data);
  const chips = useRef<HTMLDivElement>(null);
  useScrollHint(chips, summary.recording.label + summary.incidents.label + summary.jobs.label + summary.video.label);  // The last chip was cut off mid-word with nothing to show the row scrolls (#740)
  const unreachable = cameras.isError || incidents.isError;
  const maintenance = useMaintenance().data;
  const activeWindows = (maintenance?.windows ?? []).filter(window => window.state === "active");
  const endingSoon = activeWindows.some(window => window.ending_soon && window.can_end);
  const coveredLabel = maintenance?.site_active ? "Maintenance: whole site" : maintenance?.covered_camera_ids.length ? `Maintenance: ${maintenance.covered_camera_ids.length} camera${maintenance.covered_camera_ids.length === 1 ? "" : "s"}` : activeWindows.length ? `Maintenance: ${activeWindows.length} window${activeWindows.length === 1 ? "" : "s"}` : null;
  // A window this person may extend is about to end (#234): the chip says so until it is extended or ends.
  const maintenanceLabel = coveredLabel && endingSoon ? `${coveredLabel} (ends soon)` : coveredLabel;
  const alarms = useAlarmCounts();
  const inbox = useAlarmInbox();
  useLinkFromAddress();
  const counts = alarms.data;
  const openAlarms = counts ? counts.new + counts.acknowledged + counts.assigned : 0;
  const alarmLabel = !counts ? "Alarms" : counts.new ? `${counts.new} new alarm${counts.new === 1 ? "" : "s"}` : openAlarms ? `${openAlarms} open alarm${openAlarms === 1 ? "" : "s"}` : "No open alarms";
  return (
    <>
      <div className="status-area" role="status" aria-label="Operational status" ref={chips}>
        {unreachable ? <Chip tone="bad" label="Status unavailable" onClick={() => setSection("incidents")} /> : null}
        <Chip tone={summary.recording.tone} label={summary.recording.label} onClick={() => setSection("recording")} />
        <Chip tone={summary.video.tone} label={summary.video.label} onClick={() => setSection("video")} />
        <Chip tone={summary.incidents.tone} label={summary.incidents.label} onClick={() => setSection("incidents")} />
        <Chip tone={summary.jobs.tone} label={summary.jobs.label} onClick={() => setSection("jobs")} />
        {maintenanceLabel ? <Chip tone="warn" label={maintenanceLabel} onClick={() => setSection("maintenance")} /> : null}
        {sites.length ? <Chip tone={downSites.length ? "bad" : "good"} label={downSites.length ? `Sites: ${downSites.length} unreachable` : `Sites: ${sites.length} reachable`} onClick={() => setSection("sites")} /> : null}
        {failover && failover.role !== "off" ? <Chip tone={failoverTone(failover)} label={failoverLabel(failover)} onClick={() => setSection("failover")} /> : null}
        <Chip tone={counts?.new ? "bad" : openAlarms ? "warn" : "good"} label={alarmLabel} onClick={() => inbox.setOpen(true)} />
      </div>
      <Drawer open={inbox.open} onOpenChange={inbox.setOpen} title="Alarms"
              description="What rules saw. Acknowledge, assign, comment and resolve; everyone signed in sees changes within seconds.">
        <AlarmsInbox key={inbox.alarmId ?? "inbox"} initialAlarmId={inbox.alarmId} onNavigate={() => inbox.setOpen(false)} />
      </Drawer>
      <Drawer open={section !== null} onOpenChange={open => !open && setSection(null)} title="Operational status"
              description="Live video health and recording health are reported separately; a live picture does not prove footage is being written.">
        <StatusDetails summary={summary} focus={section} sites={sites} failover={failover} onClose={() => setSection(null)} />
      </Drawer>
    </>
  );
}

function CameraList({ cameras, empty }: { cameras: Camera[]; empty: string }) {
  if (!cameras.length) return <p className="muted">{empty}</p>;
  return (
    <ul className="status-list">
      {cameras.map(camera => (
        <li key={camera.id}>
          <strong>{camera.name}</strong>
          <span className="muted">{camera.recording_health.detail}</span>
        </li>
      ))}
    </ul>
  );
}

/** Windows in which alerts are quiet: what is covered, until when, what was held back, and ending one that is yours to end. */
function MaintenanceSection({ focused, onClose }: { focused: boolean; onClose: () => void }) {
  const list = useMaintenance();
  const end = useEndWindow();
  const windows = (list.data?.windows ?? []).filter(window => window.state !== "ended");
  const scope = (window: MaintenanceWindow) => (window.scope === "site" ? "The whole site" : window.scope === "groups" ? `Groups: ${window.group_names.join(", ")}` : `Cameras: ${window.camera_names.join(", ")}`);
  return (
    <section aria-labelledby="status-maintenance" data-focused={focused}>
      <h3 id="status-maintenance">Maintenance</h3>
      <p className="muted">While cameras are being worked on they send no alerts and their AI analysis pauses. Alarms are still kept, marked; recording carries on.</p>
      {windows.length ? (
        <ul className="status-list">
          {windows.map(window => (
            <li key={window.id}>
              <strong>{window.name}</strong>
              <span className="muted">
                {scope(window)} · {window.state === "upcoming" ? `starts ${new Date(window.starts_at).toLocaleString()}` : `until ${new Date(window.ends_at).toLocaleString()}`}
                {window.state === "active" ? ` · held back: ${window.suppressed_alarms} alarm${window.suppressed_alarms === 1 ? "" : "s"}, ${window.suppressed_incidents} incident notification${window.suppressed_incidents === 1 ? "" : "s"}` : ""}
              </span>
              {window.can_end ? (
                <button type="button" className="button" disabled={end.isPending} onClick={() => end.mutate(window.id)}>
                  {window.state === "upcoming" ? `Cancel ${window.name}` : `End ${window.name} now`}
                </button>
              ) : null}
              {window.state === "active" ? <ExtendWindow window={window} /> : null}
            </li>
          ))}
        </ul>
      ) : <p className="muted">No maintenance windows are open.</p>}
      <p><NavLink to="/cameras/maintenance" className="button" onClick={onClose}>Start or manage maintenance</NavLink></p>
    </section>
  );
}

const INCIDENTS_SHOWN = 8;

/** A break in a camera's signed footage stays an active incident until an administrator says, in a note, what happened (#507). */
function ChainBreakAcknowledgement({ breakId }: { breakId: string }) {
  const acknowledge = useAcknowledgeChainBreak();
  const [note, setNote] = useState("");
  return (
    <form className="chain-break-ack" onSubmit={event => { event.preventDefault(); if (note.trim()) acknowledge.mutate({ breakId, note: note.trim() }); }}>
      <label>
        What happened (kept in the security log)
        <textarea value={note} onChange={event => setNote(event.target.value)} rows={2} maxLength={2000} required />
      </label>
      <button type="submit" className="button" disabled={acknowledge.isPending || !note.trim()}>Acknowledge break</button>
      {acknowledge.error ? <p className="notice" data-tone="bad" role="alert">{acknowledge.error instanceof ApiError ? acknowledge.error.detail : "Could not acknowledge the break."}</p> : null}
    </form>
  );
}

/** The open incidents: who needs a look first, a filter, one button for the lot, and the rest behind "Show more". */
function IncidentsPanel({ open, focused }: { open: Incident[]; focused: boolean }) {
  const acknowledge = useAcknowledgeIncident();
  const [filter, setFilter] = useState<"all" | "active" | "acknowledged">("all");
  const [all, setAll] = useState(false);
  const active = open.filter(incident => incident.state === "active");
  const acknowledged = open.filter(incident => incident.state === "acknowledged");
  const shown = (filter === "active" ? active : filter === "acknowledged" ? acknowledged : [...active, ...acknowledged])
    .sort((a, b) => (a.state === b.state ? b.last_seen_at.localeCompare(a.last_seen_at) : a.state === "active" ? -1 : 1));
  const visible = all ? shown : shown.slice(0, INCIDENTS_SHOWN);
  const plain = active.filter(incident => incident.fault_type !== "footage_chain");  // A break in signed footage needs a note of its own
  const acknowledgeAll = () => { void Promise.allSettled(plain.map(incident => acknowledge.mutateAsync(incident.id))); };
  return (
    <section aria-labelledby="status-incidents" data-focused={focused}>
      <h3 id="status-incidents">Incidents</h3>
      {acknowledge.error ? <p className="notice" data-tone="bad" role="alert">{acknowledge.error instanceof ApiError ? acknowledge.error.detail : "Could not acknowledge the incident."}</p> : null}
      {open.length ? (
        <>
          <div className="status-toolbar">
            <p className="status-counts" role="status">{active.length} active · {acknowledged.length} acknowledged</p>
            <div role="group" aria-label="Show incidents" className="status-filter">
              {(["all", "active", "acknowledged"] as const).map(value => (
                <button key={value} type="button" className="button" aria-pressed={filter === value} onClick={() => { setFilter(value); setAll(false); }}>
                  {value === "all" ? "All" : value === "active" ? "Active" : "Acknowledged"}
                </button>
              ))}
            </div>
            {plain.length > 1 ? <button type="button" className="button" onClick={acknowledgeAll} disabled={acknowledge.isPending}>Acknowledge all {plain.length} active</button> : null}
          </div>
          <ul className="status-list" aria-label="Open incidents">
            {visible.map(incident => (
              <li key={incident.id}>
                <strong>{incident.summary}</strong>
                <span className="muted">
                  {incident.state === "acknowledged" ? "Acknowledged, still active" : "Active"} · last seen {formatRelative(incident.last_seen_at)}
                  {incident.recurrence_count > 1 ? ` · occurred ${incident.recurrence_count} times` : ""}
                </span>
                {incident.fault_type === "footage_chain" && typeof incident.details?.break_id === "string" ? (
                  <ChainBreakAcknowledgement breakId={incident.details.break_id} />
                ) : incident.state === "active" ? (
                  <button type="button" className="button" onClick={() => acknowledge.mutate(incident.id)} disabled={acknowledge.isPending}>
                    Acknowledge
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
          {!all && shown.length > INCIDENTS_SHOWN ? <p><button type="button" className="button" onClick={() => setAll(true)}>Show {shown.length - INCIDENTS_SHOWN} more</button></p> : null}
          {!shown.length ? <p className="muted">No {filter} incidents.</p> : null}
        </>
      ) : (
        <p className="muted">No active incidents.</p>
      )}
    </section>
  );
}

type TabInfo = { id: Section; label: string; count: number; tone: Tone };

/** One section of the status at a time: tabs with a count each, opened on the one that was asked for. */
function StatusDetails({ summary, focus, sites, failover, onClose }: { summary: StatusSummary; focus: Section | null; sites: ConsoleSite[]; failover: FailoverStatus | undefined; onClose: () => void }) {
  const maintenance = useMaintenance().data;
  const windows = (maintenance?.windows ?? []).filter(window => window.state !== "ended");
  const downSites = sites.filter(site => site.state === "unreachable" || site.state === "refused");
  const tabs: TabInfo[] = [
    { id: "incidents", label: "Incidents", count: summary.incidents.open.length, tone: summary.incidents.tone },
    { id: "recording", label: "Recording", count: summary.recording.failing.length + summary.recording.uncertain.length + summary.recording.storage.length, tone: summary.recording.tone },
    { id: "video", label: "Live video", count: summary.video.cameras.length, tone: summary.video.tone },
    { id: "jobs", label: "Exports", count: summary.jobs.active.length + summary.jobs.failed.length, tone: summary.jobs.tone },
    { id: "maintenance", label: "Maintenance", count: windows.length, tone: windows.length ? "warn" : "neutral" },
    ...(sites.length ? [{ id: "sites" as const, label: "Sites", count: downSites.length, tone: (downSites.length ? "bad" : "good") as Tone }] : []),
    ...(failover && failover.role !== "off" ? [{ id: "failover" as const, label: "Failover", count: 0, tone: failoverTone(failover) }] : []),
  ];
  const [chosen, setChosen] = useState<Section>(focus ?? "incidents");
  // Asking for another section while this is open (an export finishing, a link) moves to it.
  useEffect(() => { if (focus) setChosen(focus); }, [focus]);
  const current = tabs.some(tab => tab.id === chosen) ? chosen : tabs[0]!.id;
  return (
    <Tabs.Root className="status-details" value={current} onValueChange={value => setChosen(value as Section)}>
      <Tabs.List className="status-tabs" aria-label="Status sections">
        {tabs.map(tab => (
          <Tabs.Trigger key={tab.id} value={tab.id} className="status-tab">
            <span className="status-dot" data-tone={tab.tone} aria-hidden="true" />
            {tab.label}
            {tab.count ? <span className="tab-count" data-tone={tab.tone}>{tab.count}</span> : null}
          </Tabs.Trigger>
        ))}
      </Tabs.List>
      <Tabs.Content value="incidents"><IncidentsPanel open={summary.incidents.open} focused={focus === "incidents"} /></Tabs.Content>
      <Tabs.Content value="recording">
        <section aria-labelledby="status-recording" data-focused={focus === "recording"}>
          <h3 id="status-recording">Recording</h3>
          {summary.recording.storage.length ? (
            <div className="notice" data-tone="warn" role="status">
              <p>Footage is being written, but the disk cannot keep it for as long as the retention policy asks:</p>
              <ul className="plain-list">{summary.recording.storage.map(incident => <li key={incident.id}>{incident.summary}</li>)}</ul>
              <p>Add storage or shorten the policy under Settings, Recording &amp; storage.</p>
            </div>
          ) : null}
          <CameraList cameras={[...summary.recording.failing, ...summary.recording.uncertain]} empty={summary.recording.storage.length ? "Every enabled camera is being recorded." : "Every enabled camera is recording as its policy expects."} />
        </section>
      </Tabs.Content>
      <Tabs.Content value="video">
        <section aria-labelledby="status-video" data-focused={focus === "video"}>
          <h3 id="status-video">Live video</h3>
          <CameraList cameras={summary.video.cameras} empty="Every recorded camera has delivered fresh video recently. Freshness is measured for cameras with recording enabled." />
        </section>
      </Tabs.Content>
      <Tabs.Content value="jobs">
        <section aria-labelledby="status-jobs" data-focused={focus === "jobs"}>
          <h3 id="status-jobs">Export jobs</h3>
          <ExportJobs />
        </section>
      </Tabs.Content>
      <Tabs.Content value="maintenance"><MaintenanceSection focused={focus === "maintenance"} onClose={onClose} /></Tabs.Content>
      {sites.length ? (
        <Tabs.Content value="sites">
          <section aria-labelledby="status-sites" data-focused={focus === "sites"}>
            <h3 id="status-sites">Sites</h3>
            <ul className="status-list">
              {sites.map(site => (
                <li key={site.id}>
                  <strong>{site.name}</strong>
                  <span className="muted">
                    {site.state === "ok" ? "Reachable" : site.state === "refused" ? "Refused the console's token" : site.state === "disabled" ? "Off" : "Unreachable"}
                    {" · last contact "}{site.last_contact_at ? formatRelative(site.last_contact_at) : "never"}
                    {site.camera_count !== null ? ` · ${site.camera_count} cameras` : ""}{site.open_alarms ? ` · ${site.open_alarms} open alarms` : ""}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        </Tabs.Content>
      ) : null}
      {failover && failover.role !== "off" ? (
        <Tabs.Content value="failover">
          <section aria-labelledby="status-failover" data-focused={focus === "failover"}>
            <h3 id="status-failover">Failover</h3>
            <p>{failover.headline}</p>
            <p className="muted">
              {failover.role === "standby" ? `Last heard from the primary ${failover.last_contact_at ? formatRelative(failover.last_contact_at) : "never"}` : `Last answer from the standby ${failover.last_contact_at ? formatRelative(failover.last_contact_at) : "never"}`}
              {failover.role === "standby" ? ` · configuration copied ${failover.last_sync_at ? formatRelative(failover.last_sync_at) : "never"}` : ""}
              {failover.last_error ? ` · ${failover.last_error}` : ""}{failover.last_sync_error ? ` · ${failover.last_sync_error}` : ""}
            </p>
          </section>
        </Tabs.Content>
      ) : null}
    </Tabs.Root>
  );
}
